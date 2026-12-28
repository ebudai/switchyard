#!/usr/bin/env python3
"""SYRD-432: the Switchyard command table and help, against the launcher they came out of.

The verb tables -- `SWITCHYARD_COMMANDS`, `SWITCHYARD_UNPRIVILEGED_COMMANDS` and
`SWITCHYARD_PRIVILEGED_COMMANDS` (the rest, computed when the module loads) --
the help `switchyard --help` prints (`switchyard_help_text`) and the answer the
installed wrapper asks for before it crosses to root
(`switchyard_invocation_requires_root`) moved unchanged into
`scripts/switchyard_commands.py`; the launcher re-exports all five. This pins
what makes that safe:

- **No cycle, one set of objects**, whichever module is imported first; the
  module alone loads no other Switchyard module, never the launcher; the
  privileged set is computed from the two tables beside it, the very objects
  the launcher re-exports.
- **Seams (rule 24):** the help reads the verb list, and the root check the
  privileged set and the tenant-control check, through the launcher when they
  run, so a patch there reaches them: every case below records the functions
  and the check there, and rebinds both tables there to see the effect.
- **Callers:** `switchyard_main` calls the launcher's names, and
  `command_crossing.py` reads the unprivileged set there.
- **The behaviour is the baseline's:** the complete tables, the help (directly
  and through `switchyard_main`), every verb's root decision served and not
  served over the tenant-control bridge, help and version flags, a verb's own
  help, case-folding, unknown verbs and bare project names, and the installed
  wrapper's question. `GOLDEN` below was produced by running the BASELINE
  launcher's own definitions over the very cases embedded here (`gold432.py`),
  not typed; it is byte-identical under `env -i`, in a normal role pane and
  with another HOME, USER and COLUMNS.

Nothing touches the host: the tenant-control check and the release notice are
stand-ins, and spawns, every exec, signals, account and group lookups and
socket connections are refused for each case.
"""

from __future__ import annotations

import ast
import grp
import json
import os
import pwd
import socket
import subprocess
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

# The launcher first, as a program would: a module that imported it at load would then show up below, not crash here.
from scripts import team_launcher as t  # noqa: E402,I001
from scripts import switchyard_commands as m  # noqa: E402

from launcher_main_view import launcher_body  # noqa: E402

CHECKS = 0
MOVED = ('SWITCHYARD_COMMANDS', 'SWITCHYARD_UNPRIVILEGED_COMMANDS', 'SWITCHYARD_PRIVILEGED_COMMANDS', 'switchyard_help_text', 'switchyard_invocation_requires_root')
#: Measured on the baseline launcher: each moved body's call-time reads of launcher globals, siblings included.
SEAMS = {
    'switchyard_help_text': {'SWITCHYARD_COMMANDS': 1},
    'switchyard_invocation_requires_root': {'SWITCHYARD_PRIVILEGED_COMMANDS': 1, '_tenant_control_can_serve': 1},
}
#: Measured on the baseline launcher: every launcher definition outside the five that names them, and how often.
DISPATCH = {'switchyard_main': {'switchyard_help_text': 1, 'switchyard_invocation_requires_root': 1}}
#: Measured on the baseline: every production module that reads one of them, and how.
READERS = {'scripts/command_crossing.py': ['launcher.SWITCHYARD_UNPRIVILEGED_COMMANDS']}
#: SYRD-1092: each table gained `set-commercial`, a privileged verb, where the command puts it.
#: The BASELINE's own behaviour for the cases below (`gold432.py`, run on the baseline launcher under the guard).
#: SYRD-579 regenerated these with `run()`: each differs only by the new `reconcile-role-models`, unprivileged.
#: SYRD-247 regenerated them again: each differs only by the new `paste-image`, unprivileged and never served.
#: SYRD-599 regenerated them again: each differs only by the new `router-role`, unprivileged.
#: SYRD-694 regenerated them again: each differs only by the new `adopt-conversation`, unprivileged and never served.
#: SYRD-706 regenerated them again: each differs only by the new `database-auth`, privileged and never served.
#: SYRD-691 regenerated them again: each differs only by the new `local-model`, unprivileged and never served.
#: SYRD-750 regenerated them again: each differs only by the new `restart-role`, unprivileged and never served.
#: SYRD-842 regenerated the entries its research-stage command adds; each differs only by it.
#: SYRD-843 regenerated (or, where an entry is environment-dependent, patched by the measured delta) the entries its plan-gate command, flag, record and menu question add; each differs only by them.
#: SYRD-999 patched the measured delta of its new privileged `restart` verb, which needs root exactly when `start`
#: does: the command and privileged tables, the help's line and recognized list, and each every-verb case's entry and
#: its one `start` question of the bridge; nothing else.
#: SYRD-915 patched the measured delta of its new unprivileged `ephemeral` verb: the command table, the help's
#: line and recognized list, and each every-verb case's entry for it; nothing else.
#: SYRD-1005 patched the measured delta (the suite's own run()) of its new unprivileged, never served `vm`: the
#: command and unprivileged tables, the help's line and recognized list, and each every-verb case's entry; nothing else.
#: SYRD-1009 patched the measured delta (the suite's own run(), base and candidate) of its new unprivileged, never
#: served `vm-upgrade` and `vm-restart`: the same tables, help lines and entries; nothing else.
#: SYRD-1014 patched the measured delta (the suite's own run(), base and candidate) of its new unprivileged, never
#: served `vm-install-release`: the same tables, help lines and entries; nothing else.
#: SYRD-1115 patched the measured delta of its new unprivileged, never served `vm-resize`: the same tables, help lines
#: and entries; nothing else.
#: SYRD-1231 patched the measured delta of its new unprivileged `detective-role`: the same tables, help lines and entries;
#: nothing else.
GOLDEN = {
    # SYRD-567: design-stage joins the tables and the help, unprivileged like role-prompt.
    'the three tables': {'calls': [], 'printed': '', 'result': {'commands': ['board-skill', 'new', 'register', 'upgrade', 'repair-boundary', 'approve-desktop', 'adopt-workflow', 'migrate-workflow', 'rebind-workflow-panes', 'rebind-director', 'set-commercial', 'break-glass', 'resume-provision', 'finish-upgrade', 'cutover-roles', 'publication-status', 'rollout-log', 'recover-display', 'privileged-action', 'install-shared-release', 'release-status', 'deploy-release', 'database-auth', 'add-role', 'worker-pool', 'ephemeral', 'set-owner-identity', 'present', 'attach', 'replace-window', 'set-vcs-close-role', 'set-role-runtime', 'reconcile-role-models', 'restart-role', 'agy-credential', 'seed-role-credentials', 'role-prompt', 'design-stage', 'router-role', 'detective-role', 'documentation-gate', 'publisher', 'research-stage', 'plan-gate', 'onboarding-readiness', 'stop', 'start', 'restart', 'teardown', 'status', 'validate-models', 'paste-image', 'vm', 'vm-upgrade', 'vm-restart', 'vm-install-release', 'vm-resize', 'adopt-conversation', 'local-model'], 'privileged': {'SET': ['add-role', 'adopt-workflow', 'agy-credential', 'approve-desktop', 'break-glass', 'cutover-roles', 'database-auth', 'deploy-release', 'install-shared-release', 'migrate-workflow', 'new', 'onboarding-readiness', 'publication-status', 'rebind-director', 'rebind-workflow-panes', 'recover-display', 'register', 'release-status', 'repair-boundary', 'replace-window', 'restart', 'resume-provision', 'rollout-log', 'seed-role-credentials', 'set-commercial', 'set-owner-identity', 'set-vcs-close-role', 'start', 'stop', 'teardown', 'upgrade', 'validate-models']}, 'the same objects on the holder': [True, True, True], 'unprivileged': {'SET': ['adopt-conversation', 'attach', 'board-skill', 'design-stage', 'detective-role', 'documentation-gate', 'ephemeral', 'finish-upgrade', 'local-model', 'paste-image', 'plan-gate', 'present', 'privileged-action', 'publisher', 'reconcile-role-models', 'research-stage', 'restart-role', 'role-prompt', 'router-role', 'set-role-runtime', 'status', 'vm', 'vm-install-release', 'vm-resize', 'vm-restart', 'vm-upgrade', 'worker-pool']}}},
    'the help': {'calls': [], 'printed': '', 'result': "Usage:\n  switchyard\n  switchyard <project name or slug>\n  switchyard <command> [options]\n\nCommands:\n  board-skill      install or verify the portable board skill for every agent CLI\n  new              create and provision a new project\n  register         register an existing project config\n  set-commercial   say whether a project could make money, which decides the models it may use (the User\'s)\n  upgrade          update generated project artifacts and report release drift\n  repair-boundary  apply the reviewed repository boundary to a registered tenant\n  approve-desktop  record, show or withdraw this host's standing desktop approval\n  adopt-workflow   record an existing project's declared workflow as root's own copy\n  finish-upgrade   run the director-owned phase of an upgrade from the director's session\n  cutover-roles    legacy compatibility command (new runtimes use the project account)\n  add-role         add an implementer or auditor role, worktree, pane, and board registration\n  worker-pool      plan, apply and run a project's declared pool of interchangeable workers\n  ephemeral        switch a project to ephemeral benches of N implementers and auditors, resize, or switch back\n  present          map persistent role sessions into stable display slots at runtime\n  attach           attach this terminal to a role's live worker by project and role name\n  replace-window   replace a root-owned presentation window without stopping any worker\n  recover-display  reattach a project's disconnected Director display, as its desktop operator\n  rebind-director  replace a Director held by a provider safety hold with a fresh one on another runtime\n  break-glass      start a temporary one-operation role on another provider for a provider safety hold\n  set-vcs-close-role\n                   set which existing project role can mark tickets done\n  set-role-runtime change an existing role's agent runtime and reconnect its panes\n  reconcile-role-models\n                   keep the model each role chose, or its configured one, and restart only those\n  restart-role     restart one role's pane cleanly, reconnect its display, and recover a failed start\n  agy-credential   show, set, clear, or seed a project's agy credential\n  role-prompt      show, set, or clear a role's onboarding prompt\n  design-stage     add a designer-owned design stage and the Director's design review\n  router-role      turn on or off the Router role that picks Implementation owners\n  detective-role   turn on or off the Detective, which judges what a test batch left over\n  documentation-gate\n                   turn on or off the documentation gate, decided by a Librarian or the Director\n  publisher        turn on or off the Publisher, which publishes approved work to the integration branch\n  research-stage   turn on or off the research stage: a question, an evidence-reviewed finding, back to you\n  plan-gate        turn on or off the plan gate: a designer-owned, audited, User-approved plan you scope from\n  onboarding-readiness\n                   report whether every registered tenant has migrated director onboarding\n  stop             suspend a project: window, sessions, listener and board, reversibly\n  start            resume a suspended project in dependency order\n  restart          stop a project, then start it again\n  teardown         remove the whole tenant after one preview and its slug typed once\n  release-status   compare the shared release, deployed board, live build and both journals\n  status           list registered projects and pane liveness\n  validate-models  check configured role models without starting panes\n  paste-image      hand one copied image to a role, as the project's desktop owner\n  vm               a shell, or the command after --, in a project's own VM as its admin (the User)\n  vm-upgrade       upgrade a project VM's system, restart it, and start its tenant again (the User)\n  vm-restart       restart a project VM, its tenant stopped and started around it (the User)\n  vm-install-release\n                   install a host Switchyard release into a project VM without upgrading its tenant (the User)\n  vm-resize        show or change a project VM's memory and CPUs (the User)\n  adopt-conversation\n                   let the control role resume one legacy conversation of its own\n  local-model      preview, install and control the opt-in host-wide local model service\n\nBare project names start or attach the project. Recognized commands: board-skill, new, register, upgrade, repair-boundary, approve-desktop, adopt-workflow, migrate-workflow, rebind-workflow-panes, rebind-director, set-commercial, break-glass, resume-provision, finish-upgrade, cutover-roles, publication-status, rollout-log, recover-display, privileged-action, install-shared-release, release-status, deploy-release, database-auth, add-role, worker-pool, ephemeral, set-owner-identity, present, attach, replace-window, set-vcs-close-role, set-role-runtime, reconcile-role-models, restart-role, agy-credential, seed-role-credentials, role-prompt, design-stage, router-role, detective-role, documentation-gate, publisher, research-stage, plan-gate, onboarding-readiness, stop, start, restart, teardown, status, validate-models, paste-image, vm, vm-upgrade, vm-restart, vm-install-release, vm-resize, adopt-conversation, local-model.\n"},
    'the help, the verb list rebound on the launcher': {'calls': [], 'printed': '', 'result': "Usage:\n  switchyard\n  switchyard <project name or slug>\n  switchyard <command> [options]\n\nCommands:\n  board-skill      install or verify the portable board skill for every agent CLI\n  new              create and provision a new project\n  register         register an existing project config\n  set-commercial   say whether a project could make money, which decides the models it may use (the User\'s)\n  upgrade          update generated project artifacts and report release drift\n  repair-boundary  apply the reviewed repository boundary to a registered tenant\n  approve-desktop  record, show or withdraw this host's standing desktop approval\n  adopt-workflow   record an existing project's declared workflow as root's own copy\n  finish-upgrade   run the director-owned phase of an upgrade from the director's session\n  cutover-roles    legacy compatibility command (new runtimes use the project account)\n  add-role         add an implementer or auditor role, worktree, pane, and board registration\n  worker-pool      plan, apply and run a project's declared pool of interchangeable workers\n  ephemeral        switch a project to ephemeral benches of N implementers and auditors, resize, or switch back\n  present          map persistent role sessions into stable display slots at runtime\n  attach           attach this terminal to a role's live worker by project and role name\n  replace-window   replace a root-owned presentation window without stopping any worker\n  recover-display  reattach a project's disconnected Director display, as its desktop operator\n  rebind-director  replace a Director held by a provider safety hold with a fresh one on another runtime\n  break-glass      start a temporary one-operation role on another provider for a provider safety hold\n  set-vcs-close-role\n                   set which existing project role can mark tickets done\n  set-role-runtime change an existing role's agent runtime and reconnect its panes\n  reconcile-role-models\n                   keep the model each role chose, or its configured one, and restart only those\n  restart-role     restart one role's pane cleanly, reconnect its display, and recover a failed start\n  agy-credential   show, set, clear, or seed a project's agy credential\n  role-prompt      show, set, or clear a role's onboarding prompt\n  design-stage     add a designer-owned design stage and the Director's design review\n  router-role      turn on or off the Router role that picks Implementation owners\n  detective-role   turn on or off the Detective, which judges what a test batch left over\n  documentation-gate\n                   turn on or off the documentation gate, decided by a Librarian or the Director\n  publisher        turn on or off the Publisher, which publishes approved work to the integration branch\n  research-stage   turn on or off the research stage: a question, an evidence-reviewed finding, back to you\n  plan-gate        turn on or off the plan gate: a designer-owned, audited, User-approved plan you scope from\n  onboarding-readiness\n                   report whether every registered tenant has migrated director onboarding\n  stop             suspend a project: window, sessions, listener and board, reversibly\n  start            resume a suspended project in dependency order\n  restart          stop a project, then start it again\n  teardown         remove the whole tenant after one preview and its slug typed once\n  release-status   compare the shared release, deployed board, live build and both journals\n  status           list registered projects and pane liveness\n  validate-models  check configured role models without starting panes\n  paste-image      hand one copied image to a role, as the project's desktop owner\n  vm               a shell, or the command after --, in a project's own VM as its admin (the User)\n  vm-upgrade       upgrade a project VM's system, restart it, and start its tenant again (the User)\n  vm-restart       restart a project VM, its tenant stopped and started around it (the User)\n  vm-install-release\n                   install a host Switchyard release into a project VM without upgrading its tenant (the User)\n  vm-resize        show or change a project VM's memory and CPUs (the User)\n  adopt-conversation\n                   let the control role resume one legacy conversation of its own\n  local-model      preview, install and control the opt-in host-wide local model service\n\nBare project names start or attach the project. Recognized commands: syrd432, verbs.\n"},
    'every verb in the table, not served': {'calls': [['_tenant_control_can_serve', [['new', 'p432']], {}], ['_tenant_control_can_serve', [['register', 'p432']], {}], ['_tenant_control_can_serve', [['upgrade', 'p432']], {}], ['_tenant_control_can_serve', [['repair-boundary', 'p432']], {}], ['_tenant_control_can_serve', [['approve-desktop', 'p432']], {}], ['_tenant_control_can_serve', [['adopt-workflow', 'p432']], {}], ['_tenant_control_can_serve', [['migrate-workflow', 'p432']], {}], ['_tenant_control_can_serve', [['rebind-workflow-panes', 'p432']], {}], ['_tenant_control_can_serve', [['rebind-director', 'p432']], {}], ['_tenant_control_can_serve', [['set-commercial', 'p432']], {}], ['_tenant_control_can_serve', [['break-glass', 'p432']], {}], ['_tenant_control_can_serve', [['resume-provision', 'p432']], {}], ['_tenant_control_can_serve', [['cutover-roles', 'p432']], {}], ['_tenant_control_can_serve', [['publication-status', 'p432']], {}], ['_tenant_control_can_serve', [['rollout-log', 'p432']], {}], ['_tenant_control_can_serve', [['recover-display', 'p432']], {}], ['_tenant_control_can_serve', [['install-shared-release', 'p432']], {}], ['_tenant_control_can_serve', [['deploy-release', 'p432']], {}], ['_tenant_control_can_serve', [['database-auth', 'p432']], {}], ['_tenant_control_can_serve', [['add-role', 'p432']], {}], ['_tenant_control_can_serve', [['set-owner-identity', 'p432']], {}], ['_tenant_control_can_serve', [['replace-window', 'p432']], {}], ['_tenant_control_can_serve', [['set-vcs-close-role', 'p432']], {}], ['_tenant_control_can_serve', [['agy-credential', 'p432']], {}], ['_tenant_control_can_serve', [['seed-role-credentials', 'p432']], {}], ['_tenant_control_can_serve', [['onboarding-readiness', 'p432']], {}], ['_tenant_control_can_serve', [['stop', 'p432']], {}], ['_tenant_control_can_serve', [['start', 'p432']], {}], ['_tenant_control_can_serve', [['start', 'p432']], {}], ['_tenant_control_can_serve', [['teardown', 'p432']], {}], ['_tenant_control_can_serve', [['validate-models', 'p432']], {}]], 'printed': '', 'result': {'add-role': [True, False], 'adopt-conversation': [False, False], 'adopt-workflow': [True, False], 'agy-credential': [True, False], 'approve-desktop': [True, False], 'attach': [False, False], 'board-skill': [False, False], 'break-glass': [True, False], 'cutover-roles': [True, False], 'database-auth': [True, False], 'deploy-release': [True, False], 'design-stage': [False, False], 'detective-role': [False, False], 'documentation-gate': [False, False], 'ephemeral': [False, False], 'finish-upgrade': [False, False], 'install-shared-release': [True, False], 'local-model': [False, False], 'migrate-workflow': [True, False], 'new': [True, False], 'onboarding-readiness': [True, False], 'paste-image': [False, False], 'plan-gate': [False, False], 'present': [False, False], 'privileged-action': [False, False], 'publication-status': [True, False], 'publisher': [False, False], 'rebind-director': [True, False], 'rebind-workflow-panes': [True, False], 'reconcile-role-models': [False, False], 'recover-display': [True, False], 'register': [True, False], 'release-status': [True, False], 'repair-boundary': [True, False], 'replace-window': [True, False], 'research-stage': [False, False], 'restart': [True, False], 'restart-role': [False, False], 'resume-provision': [True, False], 'role-prompt': [False, False], 'rollout-log': [True, False], 'router-role': [False, False], 'seed-role-credentials': [True, False], 'set-commercial': [True, False], 'set-owner-identity': [True, False], 'set-role-runtime': [False, False], 'set-vcs-close-role': [True, False], 'start': [True, False], 'status': [False, False], 'stop': [True, False], 'teardown': [True, False], 'upgrade': [True, False], 'validate-models': [True, False], 'vm': [False, False], 'vm-install-release': [False, False], 'vm-resize': [False, False], 'vm-restart': [False, False], 'vm-upgrade': [False, False], 'worker-pool': [False, False]}},
    'every verb in the table, served over the bridge': {'calls': [['_tenant_control_can_serve', [['new', 'p432']], {}], ['_tenant_control_can_serve', [['register', 'p432']], {}], ['_tenant_control_can_serve', [['upgrade', 'p432']], {}], ['_tenant_control_can_serve', [['repair-boundary', 'p432']], {}], ['_tenant_control_can_serve', [['approve-desktop', 'p432']], {}], ['_tenant_control_can_serve', [['adopt-workflow', 'p432']], {}], ['_tenant_control_can_serve', [['migrate-workflow', 'p432']], {}], ['_tenant_control_can_serve', [['rebind-workflow-panes', 'p432']], {}], ['_tenant_control_can_serve', [['rebind-director', 'p432']], {}], ['_tenant_control_can_serve', [['set-commercial', 'p432']], {}], ['_tenant_control_can_serve', [['break-glass', 'p432']], {}], ['_tenant_control_can_serve', [['resume-provision', 'p432']], {}], ['_tenant_control_can_serve', [['cutover-roles', 'p432']], {}], ['_tenant_control_can_serve', [['publication-status', 'p432']], {}], ['_tenant_control_can_serve', [['rollout-log', 'p432']], {}], ['_tenant_control_can_serve', [['recover-display', 'p432']], {}], ['_tenant_control_can_serve', [['install-shared-release', 'p432']], {}], ['_tenant_control_can_serve', [['release-status', 'p432']], {}], ['_tenant_control_can_serve', [['deploy-release', 'p432']], {}], ['_tenant_control_can_serve', [['database-auth', 'p432']], {}], ['_tenant_control_can_serve', [['add-role', 'p432']], {}], ['_tenant_control_can_serve', [['set-owner-identity', 'p432']], {}], ['_tenant_control_can_serve', [['replace-window', 'p432']], {}], ['_tenant_control_can_serve', [['set-vcs-close-role', 'p432']], {}], ['_tenant_control_can_serve', [['agy-credential', 'p432']], {}], ['_tenant_control_can_serve', [['seed-role-credentials', 'p432']], {}], ['_tenant_control_can_serve', [['onboarding-readiness', 'p432']], {}], ['_tenant_control_can_serve', [['stop', 'p432']], {}], ['_tenant_control_can_serve', [['start', 'p432']], {}], ['_tenant_control_can_serve', [['start', 'p432']], {}], ['_tenant_control_can_serve', [['teardown', 'p432']], {}], ['_tenant_control_can_serve', [['validate-models', 'p432']], {}]], 'printed': '', 'result': {'add-role': [False, False], 'adopt-conversation': [False, False], 'adopt-workflow': [False, False], 'agy-credential': [False, False], 'approve-desktop': [False, False], 'attach': [False, False], 'board-skill': [False, False], 'break-glass': [False, False], 'cutover-roles': [False, False], 'database-auth': [False, False], 'deploy-release': [False, False], 'design-stage': [False, False], 'detective-role': [False, False], 'documentation-gate': [False, False], 'ephemeral': [False, False], 'finish-upgrade': [False, False], 'install-shared-release': [False, False], 'local-model': [False, False], 'migrate-workflow': [False, False], 'new': [False, False], 'onboarding-readiness': [False, False], 'paste-image': [False, False], 'plan-gate': [False, False], 'present': [False, False], 'privileged-action': [False, False], 'publication-status': [False, False], 'publisher': [False, False], 'rebind-director': [False, False], 'rebind-workflow-panes': [False, False], 'reconcile-role-models': [False, False], 'recover-display': [False, False], 'register': [False, False], 'release-status': [False, False], 'repair-boundary': [False, False], 'replace-window': [False, False], 'research-stage': [False, False], 'restart': [False, False], 'restart-role': [False, False], 'resume-provision': [False, False], 'role-prompt': [False, False], 'rollout-log': [False, False], 'router-role': [False, False], 'seed-role-credentials': [False, False], 'set-commercial': [False, False], 'set-owner-identity': [False, False], 'set-role-runtime': [False, False], 'set-vcs-close-role': [False, False], 'start': [False, False], 'status': [False, False], 'stop': [False, False], 'teardown': [False, False], 'upgrade': [False, False], 'validate-models': [False, False], 'vm': [False, False], 'vm-install-release': [False, False], 'vm-resize': [False, False], 'vm-restart': [False, False], 'vm-upgrade': [False, False], 'worker-pool': [False, False]}},
    'root: no arguments': {'result': False, 'calls': [], 'printed': ''},
    'root: --help': {'result': False, 'calls': [], 'printed': ''},
    'root: -h': {'result': False, 'calls': [], 'printed': ''},
    'root: help': {'result': False, 'calls': [], 'printed': ''},
    'root: --version': {'result': False, 'calls': [], 'printed': ''},
    'root: version': {'result': False, 'calls': [], 'printed': ''},
    'root: a privileged verb': {'result': True, 'calls': [['_tenant_control_can_serve', [['upgrade', 'p432']], {}]], 'printed': ''},
    'root: a privileged verb, served over the bridge': {'result': False, 'calls': [['_tenant_control_can_serve', [['stop', 'p432']], {}]], 'printed': ''},
    'root: a privileged verb, not served': {'result': True, 'calls': [['_tenant_control_can_serve', [['stop', 'p432']], {}]], 'printed': ''},
    'root: an unprivileged verb': {'result': False, 'calls': [], 'printed': ''},
    'root: an unprivileged verb the bridge would serve': {'result': False, 'calls': [], 'printed': ''},
    "root: a privileged verb's own -h": {'result': False, 'calls': [], 'printed': ''},
    "root: a privileged verb's own --help": {'result': False, 'calls': [], 'printed': ''},
    "root: help as a verb's argument is not a help flag": {'result': True, 'calls': [['_tenant_control_can_serve', [['upgrade', 'help']], {}]], 'printed': ''},
    'root: a verb in capitals': {'result': True, 'calls': [['_tenant_control_can_serve', [['UPGRADE', 'p432']], {}]], 'printed': ''},
    'root: a verb in capitals, served': {'result': False, 'calls': [['_tenant_control_can_serve', [['STOP', 'p432']], {}]], 'printed': ''},
    'root: an unknown verb': {'result': False, 'calls': [], 'printed': ''},
    'root: a bare project name': {'result': False, 'calls': [], 'printed': ''},
    'root: a bare project name with a space': {'result': False, 'calls': [], 'printed': ''},
    'root: the privileged set rebound on the launcher': {'result': True, 'calls': [['_tenant_control_can_serve', [['frobnicate']], {}]], 'printed': ''},
    'root: the privileged set rebound empty': {'result': False, 'calls': [], 'printed': ''},
    'root: -h never crosses, even were it a privileged verb': {'result': False, 'calls': [], 'printed': ''},
    'root: --help never crosses, even were it a privileged verb': {'result': False, 'calls': [], 'printed': ''},
    'root: help never crosses, even were it a privileged verb': {'result': False, 'calls': [], 'printed': ''},
    'root: --version never crosses, even were it a privileged verb': {'result': False, 'calls': [], 'printed': ''},
    'root: version never crosses, even were it a privileged verb': {'result': False, 'calls': [], 'printed': ''},
    'switchyard --help, through switchyard_main': {'calls': [['report_installed_release_version', [], {}], ['switchyard_help_text', [], {}]], 'printed': "Usage:\n  switchyard\n  switchyard <project name or slug>\n  switchyard <command> [options]\n\nCommands:\n  board-skill      install or verify the portable board skill for every agent CLI\n  new              create and provision a new project\n  register         register an existing project config\n  set-commercial   say whether a project could make money, which decides the models it may use (the User\'s)\n  upgrade          update generated project artifacts and report release drift\n  repair-boundary  apply the reviewed repository boundary to a registered tenant\n  approve-desktop  record, show or withdraw this host's standing desktop approval\n  adopt-workflow   record an existing project's declared workflow as root's own copy\n  finish-upgrade   run the director-owned phase of an upgrade from the director's session\n  cutover-roles    legacy compatibility command (new runtimes use the project account)\n  add-role         add an implementer or auditor role, worktree, pane, and board registration\n  worker-pool      plan, apply and run a project's declared pool of interchangeable workers\n  ephemeral        switch a project to ephemeral benches of N implementers and auditors, resize, or switch back\n  present          map persistent role sessions into stable display slots at runtime\n  attach           attach this terminal to a role's live worker by project and role name\n  replace-window   replace a root-owned presentation window without stopping any worker\n  recover-display  reattach a project's disconnected Director display, as its desktop operator\n  rebind-director  replace a Director held by a provider safety hold with a fresh one on another runtime\n  break-glass      start a temporary one-operation role on another provider for a provider safety hold\n  set-vcs-close-role\n                   set which existing project role can mark tickets done\n  set-role-runtime change an existing role's agent runtime and reconnect its panes\n  reconcile-role-models\n                   keep the model each role chose, or its configured one, and restart only those\n  restart-role     restart one role's pane cleanly, reconnect its display, and recover a failed start\n  agy-credential   show, set, clear, or seed a project's agy credential\n  role-prompt      show, set, or clear a role's onboarding prompt\n  design-stage     add a designer-owned design stage and the Director's design review\n  router-role      turn on or off the Router role that picks Implementation owners\n  detective-role   turn on or off the Detective, which judges what a test batch left over\n  documentation-gate\n                   turn on or off the documentation gate, decided by a Librarian or the Director\n  publisher        turn on or off the Publisher, which publishes approved work to the integration branch\n  research-stage   turn on or off the research stage: a question, an evidence-reviewed finding, back to you\n  plan-gate        turn on or off the plan gate: a designer-owned, audited, User-approved plan you scope from\n  onboarding-readiness\n                   report whether every registered tenant has migrated director onboarding\n  stop             suspend a project: window, sessions, listener and board, reversibly\n  start            resume a suspended project in dependency order\n  restart          stop a project, then start it again\n  teardown         remove the whole tenant after one preview and its slug typed once\n  release-status   compare the shared release, deployed board, live build and both journals\n  status           list registered projects and pane liveness\n  validate-models  check configured role models without starting panes\n  paste-image      hand one copied image to a role, as the project's desktop owner\n  vm               a shell, or the command after --, in a project's own VM as its admin (the User)\n  vm-upgrade       upgrade a project VM's system, restart it, and start its tenant again (the User)\n  vm-restart       restart a project VM, its tenant stopped and started around it (the User)\n  vm-install-release\n                   install a host Switchyard release into a project VM without upgrading its tenant (the User)\n  vm-resize        show or change a project VM's memory and CPUs (the User)\n  adopt-conversation\n                   let the control role resume one legacy conversation of its own\n  local-model      preview, install and control the opt-in host-wide local model service\n\nBare project names start or attach the project. Recognized commands: board-skill, new, register, upgrade, repair-boundary, approve-desktop, adopt-workflow, migrate-workflow, rebind-workflow-panes, rebind-director, set-commercial, break-glass, resume-provision, finish-upgrade, cutover-roles, publication-status, rollout-log, recover-display, privileged-action, install-shared-release, release-status, deploy-release, database-auth, add-role, worker-pool, ephemeral, set-owner-identity, present, attach, replace-window, set-vcs-close-role, set-role-runtime, reconcile-role-models, restart-role, agy-credential, seed-role-credentials, role-prompt, design-stage, router-role, detective-role, documentation-gate, publisher, research-stage, plan-gate, onboarding-readiness, stop, start, restart, teardown, status, validate-models, paste-image, vm, vm-upgrade, vm-restart, vm-install-release, vm-resize, adopt-conversation, local-model.\n", 'result': 0},
    'switchyard help, through switchyard_main': {'calls': [['report_installed_release_version', [], {}], ['switchyard_help_text', [], {}]], 'printed': "Usage:\n  switchyard\n  switchyard <project name or slug>\n  switchyard <command> [options]\n\nCommands:\n  board-skill      install or verify the portable board skill for every agent CLI\n  new              create and provision a new project\n  register         register an existing project config\n  set-commercial   say whether a project could make money, which decides the models it may use (the User\'s)\n  upgrade          update generated project artifacts and report release drift\n  repair-boundary  apply the reviewed repository boundary to a registered tenant\n  approve-desktop  record, show or withdraw this host's standing desktop approval\n  adopt-workflow   record an existing project's declared workflow as root's own copy\n  finish-upgrade   run the director-owned phase of an upgrade from the director's session\n  cutover-roles    legacy compatibility command (new runtimes use the project account)\n  add-role         add an implementer or auditor role, worktree, pane, and board registration\n  worker-pool      plan, apply and run a project's declared pool of interchangeable workers\n  ephemeral        switch a project to ephemeral benches of N implementers and auditors, resize, or switch back\n  present          map persistent role sessions into stable display slots at runtime\n  attach           attach this terminal to a role's live worker by project and role name\n  replace-window   replace a root-owned presentation window without stopping any worker\n  recover-display  reattach a project's disconnected Director display, as its desktop operator\n  rebind-director  replace a Director held by a provider safety hold with a fresh one on another runtime\n  break-glass      start a temporary one-operation role on another provider for a provider safety hold\n  set-vcs-close-role\n                   set which existing project role can mark tickets done\n  set-role-runtime change an existing role's agent runtime and reconnect its panes\n  reconcile-role-models\n                   keep the model each role chose, or its configured one, and restart only those\n  restart-role     restart one role's pane cleanly, reconnect its display, and recover a failed start\n  agy-credential   show, set, clear, or seed a project's agy credential\n  role-prompt      show, set, or clear a role's onboarding prompt\n  design-stage     add a designer-owned design stage and the Director's design review\n  router-role      turn on or off the Router role that picks Implementation owners\n  detective-role   turn on or off the Detective, which judges what a test batch left over\n  documentation-gate\n                   turn on or off the documentation gate, decided by a Librarian or the Director\n  publisher        turn on or off the Publisher, which publishes approved work to the integration branch\n  research-stage   turn on or off the research stage: a question, an evidence-reviewed finding, back to you\n  plan-gate        turn on or off the plan gate: a designer-owned, audited, User-approved plan you scope from\n  onboarding-readiness\n                   report whether every registered tenant has migrated director onboarding\n  stop             suspend a project: window, sessions, listener and board, reversibly\n  start            resume a suspended project in dependency order\n  restart          stop a project, then start it again\n  teardown         remove the whole tenant after one preview and its slug typed once\n  release-status   compare the shared release, deployed board, live build and both journals\n  status           list registered projects and pane liveness\n  validate-models  check configured role models without starting panes\n  paste-image      hand one copied image to a role, as the project's desktop owner\n  vm               a shell, or the command after --, in a project's own VM as its admin (the User)\n  vm-upgrade       upgrade a project VM's system, restart it, and start its tenant again (the User)\n  vm-restart       restart a project VM, its tenant stopped and started around it (the User)\n  vm-install-release\n                   install a host Switchyard release into a project VM without upgrading its tenant (the User)\n  vm-resize        show or change a project VM's memory and CPUs (the User)\n  adopt-conversation\n                   let the control role resume one legacy conversation of its own\n  local-model      preview, install and control the opt-in host-wide local model service\n\nBare project names start or attach the project. Recognized commands: board-skill, new, register, upgrade, repair-boundary, approve-desktop, adopt-workflow, migrate-workflow, rebind-workflow-panes, rebind-director, set-commercial, break-glass, resume-provision, finish-upgrade, cutover-roles, publication-status, rollout-log, recover-display, privileged-action, install-shared-release, release-status, deploy-release, database-auth, add-role, worker-pool, ephemeral, set-owner-identity, present, attach, replace-window, set-vcs-close-role, set-role-runtime, reconcile-role-models, restart-role, agy-credential, seed-role-credentials, role-prompt, design-stage, router-role, detective-role, documentation-gate, publisher, research-stage, plan-gate, onboarding-readiness, stop, start, restart, teardown, status, validate-models, paste-image, vm, vm-upgrade, vm-restart, vm-install-release, vm-resize, adopt-conversation, local-model.\n", 'result': 0},
    "the wrapper's question, a privileged verb": {'result': 0, 'calls': [['switchyard_invocation_requires_root', [['upgrade', 'p432']], {}], ['_tenant_control_can_serve', [['upgrade', 'p432']], {}]], 'printed': 'requires-root\n'},
    "the wrapper's question, served over the bridge": {'result': 0, 'calls': [['switchyard_invocation_requires_root', [['stop', 'p432']], {}], ['_tenant_control_can_serve', [['stop', 'p432']], {}]], 'printed': 'no-root\n'},
    "the wrapper's question, an unprivileged verb": {'result': 0, 'calls': [['switchyard_invocation_requires_root', [['status']], {}]], 'printed': 'no-root\n'},
    "the wrapper's question, nothing asked": {'result': 0, 'calls': [['switchyard_invocation_requires_root', [[]], {}]], 'printed': 'no-root\n'},
}
REACHED: set[str] = set()
#: Measured on the candidate: what importing the module alone loads -- no other Switchyard module.
DEFAULT_MODULES_LOADED = []

# --- the cases, shared verbatim with `gold432.py` (which ran them on the baseline) ------------------------------------
# A case reads the verb tables, the help, or the root decision -- directly, or through `switchyard_main` -- with every
# name they read a recorder on the launcher: the tenant-control check (which reads root-owned grants on a real host)
# answers from the case, as does the installed-release notice `switchyard_main` prints first. Recorded, in order: every
# call with its arguments, everything printed, and the result or the exact refusal.
ROOT_CASES = {
    "no arguments": [],
    "--help": ["--help"], "-h": ["-h"], "help": ["help"], "--version": ["--version"], "version": ["version"],
    "a privileged verb": ["upgrade", "p432"],
    "a privileged verb, served over the bridge": {"argv": ["stop", "p432"], "served": True},
    "a privileged verb, not served": {"argv": ["stop", "p432"], "served": False},
    "an unprivileged verb": ["status"],
    "an unprivileged verb the bridge would serve": {"argv": ["attach", "p432", "main"], "served": True},
    "a privileged verb's own -h": ["upgrade", "-h"],
    "a privileged verb's own --help": ["teardown", "--help"],
    "help as a verb's argument is not a help flag": ["upgrade", "help"],
    "a verb in capitals": ["UPGRADE", "p432"],
    "a verb in capitals, served": {"argv": ["STOP", "p432"], "served": True},
    "an unknown verb": ["frobnicate"],
    "a bare project name": ["p432"],
    "a bare project name with a space": ["P 432"],
    "the privileged set rebound on the launcher": {"argv": ["frobnicate"], "launcher": {"SWITCHYARD_PRIVILEGED_COMMANDS": frozenset({"frobnicate"})}},
    "the privileged set rebound empty": {"argv": ["upgrade", "p432"], "launcher": {"SWITCHYARD_PRIVILEGED_COMMANDS": frozenset()}},
    "-h never crosses, even were it a privileged verb": {"argv": ["-h"], "launcher": {"SWITCHYARD_PRIVILEGED_COMMANDS": frozenset({"-h", "--help", "help", "--version", "version"})}},
    "--help never crosses, even were it a privileged verb": {"argv": ["--help"], "launcher": {"SWITCHYARD_PRIVILEGED_COMMANDS": frozenset({"-h", "--help", "help", "--version", "version"})}},
    "help never crosses, even were it a privileged verb": {"argv": ["help"], "launcher": {"SWITCHYARD_PRIVILEGED_COMMANDS": frozenset({"-h", "--help", "help", "--version", "version"})}},
    "--version never crosses, even were it a privileged verb": {"argv": ["--version"], "launcher": {"SWITCHYARD_PRIVILEGED_COMMANDS": frozenset({"-h", "--help", "help", "--version", "version"})}},
    "version never crosses, even were it a privileged verb": {"argv": ["version"], "launcher": {"SWITCHYARD_PRIVILEGED_COMMANDS": frozenset({"-h", "--help", "help", "--version", "version"})}},
}
CASES = {
    "the three tables": {"call": "tables"},
    "the help": {"call": "help"},
    "the help, the verb list rebound on the launcher": {"call": "help", "launcher": {"SWITCHYARD_COMMANDS": ("syrd432", "verbs")}},
    "every verb in the table, not served": {"call": "every", "served": False},
    "every verb in the table, served over the bridge": {"call": "every", "served": True},
    **{f"root: {k}": ({"call": "root", "argv": v} if isinstance(v, list) else {"call": "root", **v}) for k, v in ROOT_CASES.items()},
    "switchyard --help, through switchyard_main": {"call": "main", "argv": ["--help"]},
    "switchyard help, through switchyard_main": {"call": "main", "argv": ["help"]},
    "the wrapper's question, a privileged verb": {"call": "main", "argv": ["--switchyard-wrapper-requires-root", "upgrade", "p432"]},
    "the wrapper's question, served over the bridge": {"call": "main", "argv": ["--switchyard-wrapper-requires-root", "stop", "p432"], "served": True},
    "the wrapper's question, an unprivileged verb": {"call": "main", "argv": ["--switchyard-wrapper-requires-root", "status"]},
    "the wrapper's question, nothing asked": {"call": "main", "argv": ["--switchyard-wrapper-requires-root"]},
}
FUNCTIONS = ("switchyard_help_text", "switchyard_invocation_requires_root")


def run_case(t: object, holder: object, spec: dict, reached: set) -> dict:
    """One case against `holder`'s definitions; every name they read a recorder on `t`, the launcher."""
    import contextlib
    from types import SimpleNamespace
    calls: list = []
    printed: list = []

    def norm(value):
        if isinstance(value, (list, tuple)):
            return [norm(v) for v in value]
        if isinstance(value, (set, frozenset)):
            return {"SET": sorted(norm(v) for v in value)}
        if isinstance(value, dict):
            return {str(k): norm(v) for k, v in sorted(value.items(), key=lambda kv: str(kv[0]))}
        if isinstance(value, (str, int, float, bool)) or value is None:
            return value
        return repr(value)

    def note(seam, /, *args, **kwargs):
        reached.add(seam)
        calls.append([seam, norm(list(args)), norm(dict(kwargs))])

    names = [*FUNCTIONS, "SWITCHYARD_COMMANDS", "SWITCHYARD_UNPRIVILEGED_COMMANDS", "SWITCHYARD_PRIVILEGED_COMMANDS",
             "_tenant_control_can_serve", "report_installed_release_version"]
    saved = {n: getattr(t, n) for n in names}
    try:
        under = {n: getattr(holder, n) for n in FUNCTIONS}

        def passthrough(name):
            def f(*args, **kwargs):
                note(name, *args, **kwargs)
                return saved[name](*args, **kwargs)
            return f

        def can_serve(argv):
            note("_tenant_control_can_serve", list(argv))
            return spec.get("served", False)

        on_launcher = {n: passthrough(n) for n in FUNCTIONS}
        on_launcher.update(_tenant_control_can_serve=can_serve,
                           report_installed_release_version=lambda: note("report_installed_release_version"))
        on_launcher.update(spec.get("launcher", {}))
        for n, f in on_launcher.items():
            setattr(t, n, f)
        call = spec["call"]
        try:
            with contextlib.redirect_stdout(SimpleNamespace(write=lambda s: printed.append(s) if s else None, flush=lambda: None)):
                if call == "tables":
                    got = {"commands": saved["SWITCHYARD_COMMANDS"], "unprivileged": saved["SWITCHYARD_UNPRIVILEGED_COMMANDS"],
                           "privileged": saved["SWITCHYARD_PRIVILEGED_COMMANDS"],
                           "the same objects on the holder": [getattr(holder, n, None) is saved[n] for n in
                                                              ("SWITCHYARD_COMMANDS", "SWITCHYARD_UNPRIVILEGED_COMMANDS", "SWITCHYARD_PRIVILEGED_COMMANDS")]}
                elif call == "help":
                    got = under["switchyard_help_text"]()
                elif call == "every":
                    got = {verb: [under["switchyard_invocation_requires_root"]([verb, "p432"]),
                                  under["switchyard_invocation_requires_root"]([verb, "--help"])] for verb in saved["SWITCHYARD_COMMANDS"]}
                elif call == "root":
                    got = under["switchyard_invocation_requires_root"](list(spec["argv"]))
                else:
                    got = t.switchyard_main(list(spec["argv"]))
            result = norm(got)
        except AssertionError:
            raise
        except BaseException as exc:  # noqa: BLE001 -- the baseline's own answer, whatever it raises
            result = {"raised": type(exc).__name__, "message": norm(str(exc))}
        return {"result": result, "calls": calls, "printed": "".join(printed)}
    finally:
        for n, f in saved.items():
            setattr(t, n, f)
# ----------------------------------------------------------------------------------------------------------------------


def check(condition: bool, detail: str) -> None:
    global CHECKS
    assert condition, detail
    CHECKS += 1


def python(probe: str) -> subprocess.CompletedProcess[str]:
    return subprocess.run([sys.executable, "-c", probe], cwd=ROOT, capture_output=True, text=True,
                          env={"PATH": "/usr/bin:/bin"}, check=False)


class patched:
    def __init__(self, target: object, **values: object) -> None:
        self.target, self.values = target, values

    def __enter__(self) -> None:
        self.saved = {name: getattr(self.target, name) for name in self.values}
        for name, value in self.values.items():
            setattr(self.target, name, value)

    def __exit__(self, *exc: object) -> None:
        for name, value in self.saved.items():
            setattr(self.target, name, value)


def refuse(what: str):
    def refused(*args: object, **kwargs: object) -> object:
        raise AssertionError(f"{what} was called: {args} {kwargs}")
    return refused


EXECS = ("execv", "execve", "execvp", "execvpe", "execl", "execle", "execlp", "execlpe")


class contained:
    """Spawns, every exec, signals, connections and real account/group lookups refused."""

    def __enter__(self) -> None:
        self.parts = [patched(subprocess, run=refuse("subprocess.run"), Popen=refuse("subprocess.Popen")),
                      patched(os, kill=refuse("os.kill"), system=refuse("os.system"), **{name: refuse(f"os.{name}") for name in EXECS}),
                      patched(pwd, getpwnam=refuse("pwd.getpwnam"), getpwuid=refuse("pwd.getpwuid")),
                      patched(grp, getgrgid=refuse("grp.getgrgid"), getgrnam=refuse("grp.getgrnam")),
                      patched(socket.socket, connect=refuse("socket.connect"), connect_ex=refuse("socket.connect_ex"))]
        for part in self.parts:
            part.__enter__()

    def __exit__(self, *exc: object) -> None:
        for part in reversed(self.parts):
            part.__exit__(*exc)


def run(holder: object, spec: dict) -> dict:
    with contained():
        return json.loads(json.dumps(run_case(t, holder, spec, REACHED)))


def test_the_guard_itself_refuses_a_spawn_an_exec_a_lookup_and_a_connection() -> None:
    attempts = [lambda: subprocess.run(["true"]), lambda: subprocess.Popen(["true"]), lambda: os.kill(os.getpid(), 0), lambda: os.system("true"),
                lambda: pwd.getpwuid(0), lambda: grp.getgrgid(0), lambda: socket.socket().connect(("127.0.0.1", 9)),
                *(lambda name=name: getattr(os, name)("true", ["true"]) for name in EXECS)]
    for attempt in attempts:
        with contained():
            try:
                attempt()
            except AssertionError as exc:
                refused = " was called: " in str(exc)
            else:
                refused = False
        check(refused, "the guard refuses a spawn, every exec, a signal, an account or group lookup and a connection")


# --- structure -----------------------------------------------------------------------------------------------------


def test_the_module_loads_only_where_its_defaults_come_from() -> None:
    result = python("import sys, scripts.switchyard_commands as m; "
                    "print(sorted(n for n in sys.modules if n.startswith('scripts.') and n != m.__name__))")
    check(result.returncode == 0 and result.stdout.strip() == str(DEFAULT_MODULES_LOADED),
          f"it imports on its own, loading no other Switchyard module, never the launcher: {result.stdout}{result.stderr[-400:]}")


def test_either_import_order_gives_one_set_of_objects_and_no_defaults() -> None:
    for order in (("scripts.switchyard_commands", "scripts.team_launcher"), ("scripts.team_launcher", "scripts.switchyard_commands")):
        result = python("import importlib, inspect; "
                        f"[importlib.import_module(n) for n in {order!r}]; "
                        "import scripts.team_launcher as t, scripts.switchyard_commands as m; "
                        f"print(all(getattr(t, n) is getattr(m, n) for n in {MOVED!r}), "
                        "sorted(f'{n}.{k}' for n in " + repr(FUNCTIONS) + " for k, v in inspect.signature(getattr(m, n)).parameters.items() "
                        "if v.default is not inspect.Parameter.empty), "
                        "m.SWITCHYARD_PRIVILEGED_COMMANDS == frozenset(c for c in m.SWITCHYARD_COMMANDS if c not in m.SWITCHYARD_UNPRIVILEGED_COMMANDS), "
                        "not hasattr(m, 'launcher'))")
        check(result.stdout.strip() == "True [] True True", f"{' then '.join(order)}: {result.stdout}{result.stderr[-600:]}")
    import typing
    check(m.Sequence is typing.Sequence, "the one standard-library name is the module's own")


def test_the_seams_read_through_the_launcher_and_nothing_bound() -> None:
    tree = ast.parse((ROOT / "scripts" / "switchyard_commands.py").read_text(encoding="utf-8"))
    for name in FUNCTIONS:
        node = next(n for n in tree.body if getattr(n, "name", None) == name)
        through: dict[str, int] = {}
        for x in ast.walk(node):
            if isinstance(x, ast.Attribute) and isinstance(x.value, ast.Name) and x.value.id == "launcher":
                through[x.attr] = through.get(x.attr, 0) + 1
        expected = SEAMS.get(name, {})
        check(through == expected, f"{name}: each launcher name, the verb tables included, read through it exactly as often as before: {through}")
        imports = [ast.unparse(x) for x in ast.walk(node) if isinstance(x, (ast.Import, ast.ImportFrom))]
        first = 1 if ast.get_docstring(node) is not None else 0
        check(imports == ["from scripts import team_launcher as launcher"] and ast.unparse(node.body[first]) == imports[0],
              f"{name}: the launcher imported first thing, and nothing else nested (the baseline had no nested import): {imports}")
        skip = {id(y) for part in [node.returns, *(a.annotation for a in node.args.args + node.args.kwonlyargs)]
                if part is not None for y in ast.walk(part)}
        bare = sorted({x.id for x in ast.walk(node) if isinstance(x, ast.Name) and isinstance(x.ctx, ast.Load) and x.id in expected and id(x) not in skip})
        check(bare == [], f"{name}: none of them read past it: {bare}")
    top = [ast.unparse(n) for n in tree.body if isinstance(n, (ast.Import, ast.ImportFrom))]
    tc = [ast.unparse(n) for n in tree.body if isinstance(n, ast.If)]
    check(top == ["from __future__ import annotations", "from typing import Sequence"] and tc == [],
          f"the standard library only, and no TYPE_CHECKING block: {top} {tc}")
    tables = [n for n in tree.body if isinstance(n, ast.Assign)]
    privileged = next(n for n in tables if n.targets[0].id == "SWITCHYARD_PRIVILEGED_COMMANDS")
    reads = sorted({x.id for x in ast.walk(privileged.value) if isinstance(x, ast.Name) and isinstance(x.ctx, ast.Load)})
    check(reads == ["SWITCHYARD_COMMANDS", "SWITCHYARD_UNPRIVILEGED_COMMANDS", "command", "frozenset"]
          and not any(isinstance(x, ast.Name) and x.id == "launcher" for n in tables for x in ast.walk(n)),
          f"the privileged set is computed when the module loads, from the two tables beside it, never through the launcher: {reads}")
    names = [n.name if isinstance(n, ast.FunctionDef) else n.targets[0].id for n in tree.body if isinstance(n, (ast.FunctionDef, ast.ClassDef, ast.Assign))]
    # SYRD-671 adds the classification of `release-status`'s own parse, defined just before the classifier that asks
    # it; it reads the command's parser through the launcher, and nothing else of the launcher's.
    expected = list(MOVED)
    # SYRD-1085 adds the quiet question whether the command is aimed at a project moved off this machine, before both.
    expected.insert(expected.index("switchyard_invocation_requires_root"), "_runs_elsewhere")
    expected.insert(expected.index("switchyard_invocation_requires_root"), "release_status_invocation_closes")
    check(names == expected, f"the five in the launcher's order, the release-status parse before its classifier, "
                             f"and nothing else: {names}")
    parse = next(n for n in tree.body if isinstance(n, ast.FunctionDef) and n.name == "release_status_invocation_closes")
    parse_reads = sorted(x.attr for x in ast.walk(parse)
                         if isinstance(x, ast.Attribute) and isinstance(x.value, ast.Name) and x.value.id == "launcher")
    check(parse_reads == ["_build_switchyard_release_status_parser"],
          f"the release-status parse reads only the command's own parser through the launcher: {parse_reads}")


def test_the_launcher_reexports_the_five_and_its_readers_reach_them_there() -> None:
    tree = ast.parse((ROOT / "scripts" / "team_launcher.py").read_text(encoding="utf-8"))
    imports = [n for n in tree.body if isinstance(n, ast.ImportFrom) and n.module == "scripts.switchyard_commands"]
    check(len(imports) == 1 and sorted(a.name for a in imports[0].names) == sorted(MOVED) and all(a.asname is None for a in imports[0].names),
          "one explicit import of exactly the five, unaliased")
    check(imports[0].lineno < min(n.lineno for n in tree.body if isinstance(n, (ast.FunctionDef, ast.ClassDef, ast.Assign))),
          "at the top, above every definition and constant that could read them")
    defined = {getattr(n, "name", None) for n in tree.body} | {x.id for n in tree.body if isinstance(n, ast.Assign) for x in n.targets if isinstance(x, ast.Name)}
    # A neighbour stays reachable on the launcher: defined there, or -- once a later slice moves it on -- re-exported there, unaliased.
    exported = {a.name for n in tree.body if isinstance(n, ast.ImportFrom) and (n.module or "").startswith("scripts.")
                for a in n.names if a.asname is None}
    seams = {name for reads in SEAMS.values() for name in reads} - set(MOVED)
    check(not defined & set(MOVED) and seams | {"switchyard_main", "MAX_VISIBLE_PANES_PER_WINDOW", "SUPPORTED_CONFIG_CLI_NAMES",
                                                  "_project_config_path_owner_user"} <= defined | exported,
          "the launcher defines none of them, and keeps its neighbours and every seam they read, its own or re-exported")
    uses: dict = {}
    for fn in launcher_body(ROOT, tree):
        if isinstance(fn, (ast.FunctionDef, ast.ClassDef)):
            for x in ast.walk(fn):
                if isinstance(x, ast.Name) and x.id in MOVED:
                    uses.setdefault(fn.name, {}).setdefault(x.id, 0)
                    uses[fn.name][x.id] += 1
    check(uses == DISPATCH, f"switchyard_main calls them by their launcher globals, exactly as often as before: {uses}")
    past = sorted(ast.unparse(x) for x in ast.walk(tree) if isinstance(x, ast.Attribute) and x.attr in MOVED)
    loose = sorted({x.id for n in tree.body if not isinstance(n, (ast.FunctionDef, ast.ClassDef, ast.Import, ast.ImportFrom)) for x in ast.walk(n)
                    if isinstance(x, ast.Name) and x.id in MOVED})
    check(past == [] and loose == [], f"and nothing reaches past the launcher's names, or reads them at module level: {past} {loose}")
    for path, uses in READERS.items():
        source = ast.parse((ROOT / path).read_text(encoding="utf-8"))
        got = sorted(ast.unparse(x) for x in ast.walk(source) if (isinstance(x, ast.Attribute) and x.attr in MOVED) or (isinstance(x, ast.Name) and x.id in MOVED))
        check(got == uses, f"{path} still reads the unprivileged set through the launcher: {got}")


# --- behaviour -----------------------------------------------------------------------------------------------------


def with_release_status_read(golden: dict) -> dict:
    """The baseline's answer with SYRD-671's one change: `release-status <slug>` without --close is a read, which runs
    as the caller -- not root's, and decided before the control bridge is asked about it."""
    result = golden["result"]
    if not isinstance(result, dict) or "release-status" not in result:
        return golden
    read = ["release-status", "p432"]
    return {**golden, "result": {**result, "release-status": [False, result["release-status"][1]]},
            "calls": [call for call in golden["calls"] if call != ["_tenant_control_can_serve", [read], {}]]}


def test_every_answer_is_the_baselines() -> None:
    check(sorted(CASES) == sorted(GOLDEN), "every measured case is asserted, and nothing else")
    changed = sorted(label for label in GOLDEN if with_release_status_read(GOLDEN[label]) != GOLDEN[label])
    check(changed == ["every verb in the table, not served", "every verb in the table, served over the bridge"],
          f"only the two every-verb cases name release-status, and only its entry changes: {changed}")
    for label, spec in CASES.items():
        for holder in (m, t):
            got = run(holder, spec)
            check(got == with_release_status_read(GOLDEN[label]),
                  f"{label} ({holder.__name__}): the baseline's answer, every call in order, release-status read as "
                  f"the caller's: {got}")


def test_the_rules_hold_in_the_measured_record() -> None:
    def result(label):
        return GOLDEN[label]["result"]

    def seams(label):
        return [c[0] for c in GOLDEN[label]["calls"]]

    tables = result("the three tables")
    commands, unprivileged, privileged = tables["commands"], tables["unprivileged"]["SET"], tables["privileged"]["SET"]
    check(len(commands) == len(set(commands)) and set(unprivileged) <= set(commands)
          and privileged == sorted(c for c in commands if c not in unprivileged) and tables["the same objects on the holder"] == [True, True, True],
          "every verb once; the privileged set is exactly the verbs not marked unprivileged")
    check(result("the help").endswith(f"Recognized commands: {', '.join(commands)}.\n")
          and result("the help, the verb list rebound on the launcher").endswith("Recognized commands: syrd432, verbs.\n")
          and GOLDEN["switchyard --help, through switchyard_main"]["printed"] == result("the help")
          and seams("switchyard --help, through switchyard_main") == ["report_installed_release_version", "switchyard_help_text"],
          "the help names every verb from the launcher's table when it runs, and switchyard_main prints it after the release notice")
    every, served = result("every verb in the table, not served"), result("every verb in the table, served over the bridge")
    check(every == {verb: [verb in privileged, False] for verb in commands} and served == {verb: [False, False] for verb in commands},
          "a privileged verb needs root unless the bridge serves it; no verb's own help does")
    check(not any(result(f"root: {k}") for k in ("no arguments", "--help", "-h", "help", "--version", "version", "an unprivileged verb",
                                                 "an unknown verb", "a bare project name", "a bare project name with a space",
                                                 "a privileged verb's own -h", "a privileged verb's own --help"))
          and seams("root: an unprivileged verb the bridge would serve") == [],
          "help, version, unprivileged and unknown verbs and bare project names never cross, and never ask the bridge")
    check(result("root: a verb in capitals") is True and result("root: a verb in capitals, served") is False
          and result("root: help as a verb's argument is not a help flag") is True
          and GOLDEN["root: a privileged verb, served over the bridge"]["calls"] == [["_tenant_control_can_serve", [["stop", "p432"]], {}]],
          "the verb is case-folded; only -h and --help after it are help; the bridge is asked with the whole argv")
    check(all(result(f"root: {w} never crosses, even were it a privileged verb") is False and not GOLDEN[f"root: {w} never crosses, even were it a privileged verb"]["calls"]
              for w in ("-h", "--help", "help", "--version", "version")),
          "the help and version words answer before the verb tables are consulted, and never ask the bridge")
    check(result("root: the privileged set rebound on the launcher") is True and result("root: the privileged set rebound empty") is False,
          "the privileged set is the launcher's when the check runs")
    check([GOLDEN[f"the wrapper's question, {k}"]["printed"] for k in ("a privileged verb", "served over the bridge", "an unprivileged verb", "nothing asked")]
          == ["requires-root\n", "no-root\n", "no-root\n", "no-root\n"],
          "the installed wrapper's question is answered through the launcher's name, one word per answer")


def test_every_launcher_seam_is_reached() -> None:
    # Both functions are recorders on the launcher (switchyard_main reaches them there), and so is the tenant-control
    # check; the two verb tables they read are rebound there by their own cases, and change the answer.
    names = {name for reads in SEAMS.values() for name in reads}
    constants = {name for name in names if not callable(getattr(t, name))}
    check((names - constants) | set(FUNCTIONS) <= REACHED, f"a recorder on the launcher reached every function: missing {sorted((names - constants) | set(FUNCTIONS) - REACHED)}")
    rebound = {name for spec in CASES.values() for name in spec.get("launcher", {})}
    check(constants == rebound == {"SWITCHYARD_COMMANDS", "SWITCHYARD_PRIVILEGED_COMMANDS"}, f"and every table rebound: {sorted(constants)} {sorted(rebound)}")


STRUCTURE = ("test_the_module_loads_only_where_its_defaults_come_from", "test_either_import_order_gives_one_set_of_objects_and_no_defaults",
             "test_the_seams_read_through_the_launcher_and_nothing_bound", "test_the_launcher_reexports_the_five_and_its_readers_reach_them_there")
LAST = ("test_every_launcher_seam_is_reached",)


def main() -> int:
    names = sorted(name for name, value in globals().items() if name.startswith("test_") and callable(value))
    for name in [*STRUCTURE, *(name for name in names if name not in STRUCTURE + LAST), *LAST]:
        globals()[name]()
    print(f"switchyard_commands_boundary_test: {CHECKS} checks ok")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
