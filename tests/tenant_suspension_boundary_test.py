#!/usr/bin/env python3
"""SYRD-405: reversible tenant suspend and resume, against the launcher they came out of.

`suspend_tenant` and `resume_tenant` moved unchanged into
`scripts/tenant_suspension.py`, and the launcher re-exports both. This pins
what makes that safe:

- **No cycle, one set of objects**, whichever module is imported first; the
  module alone loads nothing of Switchyard's; the `runner=subprocess.run`,
  `signaller=os.kill`, `print_func=print`, `gui_user=""` and `proc_root=None`
  defaults are the ones bound when each is defined; `ProjectConfig` is an
  annotation only.
- **Seams (rule 24):** the board and listener units, the window, the
  sessions, residual containment and the staged tooling are read through the
  launcher as often as before, so a patch there reaches each of them -- every
  case below runs with all eleven standing in on the launcher, and their
  defining modules refuse to be called directly.
- **Dispatch:** `switchyard_main` still calls both by its own globals, as
  often as before.
- **Order and failure are the baseline's:** a suspension attempts every step
  (window, sessions, residual processes, listener, board) and returns every
  problem; a resume repairs the staged tooling first, then the board, then --
  only once the board is up -- the listener, and stops at the first boundary
  that fails. `GOLDEN` below was produced by running the BASELINE launcher's
  own functions with identical stand-ins (`gold405.py`), not typed: every
  combination of suspend failures, and every path through resume.

Nothing is suspended or resumed: every step is a recorder, the runner and the
signaller are passed on and never called, and the real `subprocess.run`,
`subprocess.Popen` and `os.kill` are refused for every case.
"""

from __future__ import annotations

import ast
import builtins
import contextlib
import io
import itertools
import os
import subprocess
import sys
from pathlib import Path
from types import SimpleNamespace

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

# The launcher first, as a program would: a module that imported it at load would then show up below, not crash here.
from scripts import team_launcher as t  # noqa: E402,I001
from scripts import tenant_suspension as m  # noqa: E402
from scripts import tenant_suspension_record as record  # noqa: E402
from scripts import board_services, presentation_windows, residual_processes, staged_role_tooling  # noqa: E402

from launcher_main_view import launcher_body  # noqa: E402

CHECKS = 0
MOVED = ("suspend_tenant", "resume_tenant")
#: Measured on the baseline launcher: each moved body's call-time reads of launcher globals.
SEAMS = {
    'suspend_tenant': {'_board_system_unit': 1, '_board_system_unit_action': 1, '_listener_user_unit': 1, 'close_presentation_window': 1, 'contain_residual_project_processes': 1, 'stop_owner_listener': 1, 'stop_project': 1},
    'resume_tenant': {'_board_system_unit': 3, '_board_system_unit_action': 1, '_listener_user_unit': 2, 'board_system_unit_is_active': 2, 'capture_listener_state': 1, 'ensure_staged_role_tooling': 1, 'start_owner_listener': 1},
}
#: Measured on the baseline launcher: every function that calls the two, and by what name.
DISPATCH = {'switchyard_main': {'resume_tenant': 2, 'suspend_tenant': 1}}
#: The BASELINE's own behaviour for the cases below (`gold405.py`, run on the baseline launcher under the guard).
GOLDEN = {
    'suspend:fails none': {'answer': [], 'said': ['stopped listener: atlas-listener.service', 'stopped board: atlas-board.service'], 'stdout': '', 'calls': [['close_presentation_window', ['CONFIG'], {'config_path': '/nonexistent/syrd405/atlas.json', 'gui_user': 'syrd405-viewer', 'print_func': 'SAY', 'proc_root': '/nonexistent/syrd405/proc', 'signaller': 'SIGNALLER'}], ['stop_project', ['CONFIG'], {'print_func': 'SAY', 'runner': 'RUNNER'}], ['contain_residual_project_processes', ['CONFIG'], {'print_func': 'SAY', 'proc_root': '/nonexistent/syrd405/proc', 'signaller': 'SIGNALLER'}], ['stop_owner_listener', ['CONFIG'], {'config_path': '/nonexistent/syrd405/atlas.json', 'runner': 'RUNNER'}], ['_listener_user_unit', ['CONFIG'], {}], ['say'], ['_board_system_unit_action', ['CONFIG', 'stop'], {'runner': 'RUNNER'}], ['_board_system_unit', ['CONFIG'], {}], ['say']]},
    'suspend:fails board': {'answer': ['the board would not stop'], 'said': ['stopped listener: atlas-listener.service'], 'stdout': '', 'calls': [['close_presentation_window', ['CONFIG'], {'config_path': '/nonexistent/syrd405/atlas.json', 'gui_user': 'syrd405-viewer', 'print_func': 'SAY', 'proc_root': '/nonexistent/syrd405/proc', 'signaller': 'SIGNALLER'}], ['stop_project', ['CONFIG'], {'print_func': 'SAY', 'runner': 'RUNNER'}], ['contain_residual_project_processes', ['CONFIG'], {'print_func': 'SAY', 'proc_root': '/nonexistent/syrd405/proc', 'signaller': 'SIGNALLER'}], ['stop_owner_listener', ['CONFIG'], {'config_path': '/nonexistent/syrd405/atlas.json', 'runner': 'RUNNER'}], ['_listener_user_unit', ['CONFIG'], {}], ['say'], ['_board_system_unit_action', ['CONFIG', 'stop'], {'runner': 'RUNNER'}]]},
    'suspend:fails listener': {'answer': ['the listener would not stop'], 'said': ['stopped board: atlas-board.service'], 'stdout': '', 'calls': [['close_presentation_window', ['CONFIG'], {'config_path': '/nonexistent/syrd405/atlas.json', 'gui_user': 'syrd405-viewer', 'print_func': 'SAY', 'proc_root': '/nonexistent/syrd405/proc', 'signaller': 'SIGNALLER'}], ['stop_project', ['CONFIG'], {'print_func': 'SAY', 'runner': 'RUNNER'}], ['contain_residual_project_processes', ['CONFIG'], {'print_func': 'SAY', 'proc_root': '/nonexistent/syrd405/proc', 'signaller': 'SIGNALLER'}], ['stop_owner_listener', ['CONFIG'], {'config_path': '/nonexistent/syrd405/atlas.json', 'runner': 'RUNNER'}], ['_board_system_unit_action', ['CONFIG', 'stop'], {'runner': 'RUNNER'}], ['_board_system_unit', ['CONFIG'], {}], ['say']]},
    'suspend:fails listener,board': {'answer': ['the listener would not stop', 'the board would not stop'], 'said': [], 'stdout': '', 'calls': [['close_presentation_window', ['CONFIG'], {'config_path': '/nonexistent/syrd405/atlas.json', 'gui_user': 'syrd405-viewer', 'print_func': 'SAY', 'proc_root': '/nonexistent/syrd405/proc', 'signaller': 'SIGNALLER'}], ['stop_project', ['CONFIG'], {'print_func': 'SAY', 'runner': 'RUNNER'}], ['contain_residual_project_processes', ['CONFIG'], {'print_func': 'SAY', 'proc_root': '/nonexistent/syrd405/proc', 'signaller': 'SIGNALLER'}], ['stop_owner_listener', ['CONFIG'], {'config_path': '/nonexistent/syrd405/atlas.json', 'runner': 'RUNNER'}], ['_board_system_unit_action', ['CONFIG', 'stop'], {'runner': 'RUNNER'}]]},
    'suspend:fails residual': {'answer': ['pid 41 escaped'], 'said': ['stopped listener: atlas-listener.service', 'stopped board: atlas-board.service'], 'stdout': '', 'calls': [['close_presentation_window', ['CONFIG'], {'config_path': '/nonexistent/syrd405/atlas.json', 'gui_user': 'syrd405-viewer', 'print_func': 'SAY', 'proc_root': '/nonexistent/syrd405/proc', 'signaller': 'SIGNALLER'}], ['stop_project', ['CONFIG'], {'print_func': 'SAY', 'runner': 'RUNNER'}], ['contain_residual_project_processes', ['CONFIG'], {'print_func': 'SAY', 'proc_root': '/nonexistent/syrd405/proc', 'signaller': 'SIGNALLER'}], ['stop_owner_listener', ['CONFIG'], {'config_path': '/nonexistent/syrd405/atlas.json', 'runner': 'RUNNER'}], ['_listener_user_unit', ['CONFIG'], {}], ['say'], ['_board_system_unit_action', ['CONFIG', 'stop'], {'runner': 'RUNNER'}], ['_board_system_unit', ['CONFIG'], {}], ['say']]},
    'suspend:fails residual,board': {'answer': ['pid 41 escaped', 'the board would not stop'], 'said': ['stopped listener: atlas-listener.service'], 'stdout': '', 'calls': [['close_presentation_window', ['CONFIG'], {'config_path': '/nonexistent/syrd405/atlas.json', 'gui_user': 'syrd405-viewer', 'print_func': 'SAY', 'proc_root': '/nonexistent/syrd405/proc', 'signaller': 'SIGNALLER'}], ['stop_project', ['CONFIG'], {'print_func': 'SAY', 'runner': 'RUNNER'}], ['contain_residual_project_processes', ['CONFIG'], {'print_func': 'SAY', 'proc_root': '/nonexistent/syrd405/proc', 'signaller': 'SIGNALLER'}], ['stop_owner_listener', ['CONFIG'], {'config_path': '/nonexistent/syrd405/atlas.json', 'runner': 'RUNNER'}], ['_listener_user_unit', ['CONFIG'], {}], ['say'], ['_board_system_unit_action', ['CONFIG', 'stop'], {'runner': 'RUNNER'}]]},
    'suspend:fails residual,listener': {'answer': ['pid 41 escaped', 'the listener would not stop'], 'said': ['stopped board: atlas-board.service'], 'stdout': '', 'calls': [['close_presentation_window', ['CONFIG'], {'config_path': '/nonexistent/syrd405/atlas.json', 'gui_user': 'syrd405-viewer', 'print_func': 'SAY', 'proc_root': '/nonexistent/syrd405/proc', 'signaller': 'SIGNALLER'}], ['stop_project', ['CONFIG'], {'print_func': 'SAY', 'runner': 'RUNNER'}], ['contain_residual_project_processes', ['CONFIG'], {'print_func': 'SAY', 'proc_root': '/nonexistent/syrd405/proc', 'signaller': 'SIGNALLER'}], ['stop_owner_listener', ['CONFIG'], {'config_path': '/nonexistent/syrd405/atlas.json', 'runner': 'RUNNER'}], ['_board_system_unit_action', ['CONFIG', 'stop'], {'runner': 'RUNNER'}], ['_board_system_unit', ['CONFIG'], {}], ['say']]},
    'suspend:fails residual,listener,board': {'answer': ['pid 41 escaped', 'the listener would not stop', 'the board would not stop'], 'said': [], 'stdout': '', 'calls': [['close_presentation_window', ['CONFIG'], {'config_path': '/nonexistent/syrd405/atlas.json', 'gui_user': 'syrd405-viewer', 'print_func': 'SAY', 'proc_root': '/nonexistent/syrd405/proc', 'signaller': 'SIGNALLER'}], ['stop_project', ['CONFIG'], {'print_func': 'SAY', 'runner': 'RUNNER'}], ['contain_residual_project_processes', ['CONFIG'], {'print_func': 'SAY', 'proc_root': '/nonexistent/syrd405/proc', 'signaller': 'SIGNALLER'}], ['stop_owner_listener', ['CONFIG'], {'config_path': '/nonexistent/syrd405/atlas.json', 'runner': 'RUNNER'}], ['_board_system_unit_action', ['CONFIG', 'stop'], {'runner': 'RUNNER'}]]},
    'suspend:fails sessions': {'answer': ['not every atlas session could be stopped'], 'said': ['stopped listener: atlas-listener.service', 'stopped board: atlas-board.service'], 'stdout': '', 'calls': [['close_presentation_window', ['CONFIG'], {'config_path': '/nonexistent/syrd405/atlas.json', 'gui_user': 'syrd405-viewer', 'print_func': 'SAY', 'proc_root': '/nonexistent/syrd405/proc', 'signaller': 'SIGNALLER'}], ['stop_project', ['CONFIG'], {'print_func': 'SAY', 'runner': 'RUNNER'}], ['contain_residual_project_processes', ['CONFIG'], {'print_func': 'SAY', 'proc_root': '/nonexistent/syrd405/proc', 'signaller': 'SIGNALLER'}], ['stop_owner_listener', ['CONFIG'], {'config_path': '/nonexistent/syrd405/atlas.json', 'runner': 'RUNNER'}], ['_listener_user_unit', ['CONFIG'], {}], ['say'], ['_board_system_unit_action', ['CONFIG', 'stop'], {'runner': 'RUNNER'}], ['_board_system_unit', ['CONFIG'], {}], ['say']]},
    'suspend:fails sessions,board': {'answer': ['not every atlas session could be stopped', 'the board would not stop'], 'said': ['stopped listener: atlas-listener.service'], 'stdout': '', 'calls': [['close_presentation_window', ['CONFIG'], {'config_path': '/nonexistent/syrd405/atlas.json', 'gui_user': 'syrd405-viewer', 'print_func': 'SAY', 'proc_root': '/nonexistent/syrd405/proc', 'signaller': 'SIGNALLER'}], ['stop_project', ['CONFIG'], {'print_func': 'SAY', 'runner': 'RUNNER'}], ['contain_residual_project_processes', ['CONFIG'], {'print_func': 'SAY', 'proc_root': '/nonexistent/syrd405/proc', 'signaller': 'SIGNALLER'}], ['stop_owner_listener', ['CONFIG'], {'config_path': '/nonexistent/syrd405/atlas.json', 'runner': 'RUNNER'}], ['_listener_user_unit', ['CONFIG'], {}], ['say'], ['_board_system_unit_action', ['CONFIG', 'stop'], {'runner': 'RUNNER'}]]},
    'suspend:fails sessions,listener': {'answer': ['not every atlas session could be stopped', 'the listener would not stop'], 'said': ['stopped board: atlas-board.service'], 'stdout': '', 'calls': [['close_presentation_window', ['CONFIG'], {'config_path': '/nonexistent/syrd405/atlas.json', 'gui_user': 'syrd405-viewer', 'print_func': 'SAY', 'proc_root': '/nonexistent/syrd405/proc', 'signaller': 'SIGNALLER'}], ['stop_project', ['CONFIG'], {'print_func': 'SAY', 'runner': 'RUNNER'}], ['contain_residual_project_processes', ['CONFIG'], {'print_func': 'SAY', 'proc_root': '/nonexistent/syrd405/proc', 'signaller': 'SIGNALLER'}], ['stop_owner_listener', ['CONFIG'], {'config_path': '/nonexistent/syrd405/atlas.json', 'runner': 'RUNNER'}], ['_board_system_unit_action', ['CONFIG', 'stop'], {'runner': 'RUNNER'}], ['_board_system_unit', ['CONFIG'], {}], ['say']]},
    'suspend:fails sessions,listener,board': {'answer': ['not every atlas session could be stopped', 'the listener would not stop', 'the board would not stop'], 'said': [], 'stdout': '', 'calls': [['close_presentation_window', ['CONFIG'], {'config_path': '/nonexistent/syrd405/atlas.json', 'gui_user': 'syrd405-viewer', 'print_func': 'SAY', 'proc_root': '/nonexistent/syrd405/proc', 'signaller': 'SIGNALLER'}], ['stop_project', ['CONFIG'], {'print_func': 'SAY', 'runner': 'RUNNER'}], ['contain_residual_project_processes', ['CONFIG'], {'print_func': 'SAY', 'proc_root': '/nonexistent/syrd405/proc', 'signaller': 'SIGNALLER'}], ['stop_owner_listener', ['CONFIG'], {'config_path': '/nonexistent/syrd405/atlas.json', 'runner': 'RUNNER'}], ['_board_system_unit_action', ['CONFIG', 'stop'], {'runner': 'RUNNER'}]]},
    'suspend:fails sessions,residual': {'answer': ['not every atlas session could be stopped', 'pid 41 escaped'], 'said': ['stopped listener: atlas-listener.service', 'stopped board: atlas-board.service'], 'stdout': '', 'calls': [['close_presentation_window', ['CONFIG'], {'config_path': '/nonexistent/syrd405/atlas.json', 'gui_user': 'syrd405-viewer', 'print_func': 'SAY', 'proc_root': '/nonexistent/syrd405/proc', 'signaller': 'SIGNALLER'}], ['stop_project', ['CONFIG'], {'print_func': 'SAY', 'runner': 'RUNNER'}], ['contain_residual_project_processes', ['CONFIG'], {'print_func': 'SAY', 'proc_root': '/nonexistent/syrd405/proc', 'signaller': 'SIGNALLER'}], ['stop_owner_listener', ['CONFIG'], {'config_path': '/nonexistent/syrd405/atlas.json', 'runner': 'RUNNER'}], ['_listener_user_unit', ['CONFIG'], {}], ['say'], ['_board_system_unit_action', ['CONFIG', 'stop'], {'runner': 'RUNNER'}], ['_board_system_unit', ['CONFIG'], {}], ['say']]},
    'suspend:fails sessions,residual,board': {'answer': ['not every atlas session could be stopped', 'pid 41 escaped', 'the board would not stop'], 'said': ['stopped listener: atlas-listener.service'], 'stdout': '', 'calls': [['close_presentation_window', ['CONFIG'], {'config_path': '/nonexistent/syrd405/atlas.json', 'gui_user': 'syrd405-viewer', 'print_func': 'SAY', 'proc_root': '/nonexistent/syrd405/proc', 'signaller': 'SIGNALLER'}], ['stop_project', ['CONFIG'], {'print_func': 'SAY', 'runner': 'RUNNER'}], ['contain_residual_project_processes', ['CONFIG'], {'print_func': 'SAY', 'proc_root': '/nonexistent/syrd405/proc', 'signaller': 'SIGNALLER'}], ['stop_owner_listener', ['CONFIG'], {'config_path': '/nonexistent/syrd405/atlas.json', 'runner': 'RUNNER'}], ['_listener_user_unit', ['CONFIG'], {}], ['say'], ['_board_system_unit_action', ['CONFIG', 'stop'], {'runner': 'RUNNER'}]]},
    'suspend:fails sessions,residual,listener': {'answer': ['not every atlas session could be stopped', 'pid 41 escaped', 'the listener would not stop'], 'said': ['stopped board: atlas-board.service'], 'stdout': '', 'calls': [['close_presentation_window', ['CONFIG'], {'config_path': '/nonexistent/syrd405/atlas.json', 'gui_user': 'syrd405-viewer', 'print_func': 'SAY', 'proc_root': '/nonexistent/syrd405/proc', 'signaller': 'SIGNALLER'}], ['stop_project', ['CONFIG'], {'print_func': 'SAY', 'runner': 'RUNNER'}], ['contain_residual_project_processes', ['CONFIG'], {'print_func': 'SAY', 'proc_root': '/nonexistent/syrd405/proc', 'signaller': 'SIGNALLER'}], ['stop_owner_listener', ['CONFIG'], {'config_path': '/nonexistent/syrd405/atlas.json', 'runner': 'RUNNER'}], ['_board_system_unit_action', ['CONFIG', 'stop'], {'runner': 'RUNNER'}], ['_board_system_unit', ['CONFIG'], {}], ['say']]},
    'suspend:fails sessions,residual,listener,board': {'answer': ['not every atlas session could be stopped', 'pid 41 escaped', 'the listener would not stop', 'the board would not stop'], 'said': [], 'stdout': '', 'calls': [['close_presentation_window', ['CONFIG'], {'config_path': '/nonexistent/syrd405/atlas.json', 'gui_user': 'syrd405-viewer', 'print_func': 'SAY', 'proc_root': '/nonexistent/syrd405/proc', 'signaller': 'SIGNALLER'}], ['stop_project', ['CONFIG'], {'print_func': 'SAY', 'runner': 'RUNNER'}], ['contain_residual_project_processes', ['CONFIG'], {'print_func': 'SAY', 'proc_root': '/nonexistent/syrd405/proc', 'signaller': 'SIGNALLER'}], ['stop_owner_listener', ['CONFIG'], {'config_path': '/nonexistent/syrd405/atlas.json', 'runner': 'RUNNER'}], ['_board_system_unit_action', ['CONFIG', 'stop'], {'runner': 'RUNNER'}]]},
    'suspend:fails window': {'answer': ['the window would not close'], 'said': ['stopped listener: atlas-listener.service', 'stopped board: atlas-board.service'], 'stdout': '', 'calls': [['close_presentation_window', ['CONFIG'], {'config_path': '/nonexistent/syrd405/atlas.json', 'gui_user': 'syrd405-viewer', 'print_func': 'SAY', 'proc_root': '/nonexistent/syrd405/proc', 'signaller': 'SIGNALLER'}], ['stop_project', ['CONFIG'], {'print_func': 'SAY', 'runner': 'RUNNER'}], ['contain_residual_project_processes', ['CONFIG'], {'print_func': 'SAY', 'proc_root': '/nonexistent/syrd405/proc', 'signaller': 'SIGNALLER'}], ['stop_owner_listener', ['CONFIG'], {'config_path': '/nonexistent/syrd405/atlas.json', 'runner': 'RUNNER'}], ['_listener_user_unit', ['CONFIG'], {}], ['say'], ['_board_system_unit_action', ['CONFIG', 'stop'], {'runner': 'RUNNER'}], ['_board_system_unit', ['CONFIG'], {}], ['say']]},
    'suspend:fails window,board': {'answer': ['the window would not close', 'the board would not stop'], 'said': ['stopped listener: atlas-listener.service'], 'stdout': '', 'calls': [['close_presentation_window', ['CONFIG'], {'config_path': '/nonexistent/syrd405/atlas.json', 'gui_user': 'syrd405-viewer', 'print_func': 'SAY', 'proc_root': '/nonexistent/syrd405/proc', 'signaller': 'SIGNALLER'}], ['stop_project', ['CONFIG'], {'print_func': 'SAY', 'runner': 'RUNNER'}], ['contain_residual_project_processes', ['CONFIG'], {'print_func': 'SAY', 'proc_root': '/nonexistent/syrd405/proc', 'signaller': 'SIGNALLER'}], ['stop_owner_listener', ['CONFIG'], {'config_path': '/nonexistent/syrd405/atlas.json', 'runner': 'RUNNER'}], ['_listener_user_unit', ['CONFIG'], {}], ['say'], ['_board_system_unit_action', ['CONFIG', 'stop'], {'runner': 'RUNNER'}]]},
    'suspend:fails window,listener': {'answer': ['the window would not close', 'the listener would not stop'], 'said': ['stopped board: atlas-board.service'], 'stdout': '', 'calls': [['close_presentation_window', ['CONFIG'], {'config_path': '/nonexistent/syrd405/atlas.json', 'gui_user': 'syrd405-viewer', 'print_func': 'SAY', 'proc_root': '/nonexistent/syrd405/proc', 'signaller': 'SIGNALLER'}], ['stop_project', ['CONFIG'], {'print_func': 'SAY', 'runner': 'RUNNER'}], ['contain_residual_project_processes', ['CONFIG'], {'print_func': 'SAY', 'proc_root': '/nonexistent/syrd405/proc', 'signaller': 'SIGNALLER'}], ['stop_owner_listener', ['CONFIG'], {'config_path': '/nonexistent/syrd405/atlas.json', 'runner': 'RUNNER'}], ['_board_system_unit_action', ['CONFIG', 'stop'], {'runner': 'RUNNER'}], ['_board_system_unit', ['CONFIG'], {}], ['say']]},
    'suspend:fails window,listener,board': {'answer': ['the window would not close', 'the listener would not stop', 'the board would not stop'], 'said': [], 'stdout': '', 'calls': [['close_presentation_window', ['CONFIG'], {'config_path': '/nonexistent/syrd405/atlas.json', 'gui_user': 'syrd405-viewer', 'print_func': 'SAY', 'proc_root': '/nonexistent/syrd405/proc', 'signaller': 'SIGNALLER'}], ['stop_project', ['CONFIG'], {'print_func': 'SAY', 'runner': 'RUNNER'}], ['contain_residual_project_processes', ['CONFIG'], {'print_func': 'SAY', 'proc_root': '/nonexistent/syrd405/proc', 'signaller': 'SIGNALLER'}], ['stop_owner_listener', ['CONFIG'], {'config_path': '/nonexistent/syrd405/atlas.json', 'runner': 'RUNNER'}], ['_board_system_unit_action', ['CONFIG', 'stop'], {'runner': 'RUNNER'}]]},
    'suspend:fails window,residual': {'answer': ['the window would not close', 'pid 41 escaped'], 'said': ['stopped listener: atlas-listener.service', 'stopped board: atlas-board.service'], 'stdout': '', 'calls': [['close_presentation_window', ['CONFIG'], {'config_path': '/nonexistent/syrd405/atlas.json', 'gui_user': 'syrd405-viewer', 'print_func': 'SAY', 'proc_root': '/nonexistent/syrd405/proc', 'signaller': 'SIGNALLER'}], ['stop_project', ['CONFIG'], {'print_func': 'SAY', 'runner': 'RUNNER'}], ['contain_residual_project_processes', ['CONFIG'], {'print_func': 'SAY', 'proc_root': '/nonexistent/syrd405/proc', 'signaller': 'SIGNALLER'}], ['stop_owner_listener', ['CONFIG'], {'config_path': '/nonexistent/syrd405/atlas.json', 'runner': 'RUNNER'}], ['_listener_user_unit', ['CONFIG'], {}], ['say'], ['_board_system_unit_action', ['CONFIG', 'stop'], {'runner': 'RUNNER'}], ['_board_system_unit', ['CONFIG'], {}], ['say']]},
    'suspend:fails window,residual,board': {'answer': ['the window would not close', 'pid 41 escaped', 'the board would not stop'], 'said': ['stopped listener: atlas-listener.service'], 'stdout': '', 'calls': [['close_presentation_window', ['CONFIG'], {'config_path': '/nonexistent/syrd405/atlas.json', 'gui_user': 'syrd405-viewer', 'print_func': 'SAY', 'proc_root': '/nonexistent/syrd405/proc', 'signaller': 'SIGNALLER'}], ['stop_project', ['CONFIG'], {'print_func': 'SAY', 'runner': 'RUNNER'}], ['contain_residual_project_processes', ['CONFIG'], {'print_func': 'SAY', 'proc_root': '/nonexistent/syrd405/proc', 'signaller': 'SIGNALLER'}], ['stop_owner_listener', ['CONFIG'], {'config_path': '/nonexistent/syrd405/atlas.json', 'runner': 'RUNNER'}], ['_listener_user_unit', ['CONFIG'], {}], ['say'], ['_board_system_unit_action', ['CONFIG', 'stop'], {'runner': 'RUNNER'}]]},
    'suspend:fails window,residual,listener': {'answer': ['the window would not close', 'pid 41 escaped', 'the listener would not stop'], 'said': ['stopped board: atlas-board.service'], 'stdout': '', 'calls': [['close_presentation_window', ['CONFIG'], {'config_path': '/nonexistent/syrd405/atlas.json', 'gui_user': 'syrd405-viewer', 'print_func': 'SAY', 'proc_root': '/nonexistent/syrd405/proc', 'signaller': 'SIGNALLER'}], ['stop_project', ['CONFIG'], {'print_func': 'SAY', 'runner': 'RUNNER'}], ['contain_residual_project_processes', ['CONFIG'], {'print_func': 'SAY', 'proc_root': '/nonexistent/syrd405/proc', 'signaller': 'SIGNALLER'}], ['stop_owner_listener', ['CONFIG'], {'config_path': '/nonexistent/syrd405/atlas.json', 'runner': 'RUNNER'}], ['_board_system_unit_action', ['CONFIG', 'stop'], {'runner': 'RUNNER'}], ['_board_system_unit', ['CONFIG'], {}], ['say']]},
    'suspend:fails window,residual,listener,board': {'answer': ['the window would not close', 'pid 41 escaped', 'the listener would not stop', 'the board would not stop'], 'said': [], 'stdout': '', 'calls': [['close_presentation_window', ['CONFIG'], {'config_path': '/nonexistent/syrd405/atlas.json', 'gui_user': 'syrd405-viewer', 'print_func': 'SAY', 'proc_root': '/nonexistent/syrd405/proc', 'signaller': 'SIGNALLER'}], ['stop_project', ['CONFIG'], {'print_func': 'SAY', 'runner': 'RUNNER'}], ['contain_residual_project_processes', ['CONFIG'], {'print_func': 'SAY', 'proc_root': '/nonexistent/syrd405/proc', 'signaller': 'SIGNALLER'}], ['stop_owner_listener', ['CONFIG'], {'config_path': '/nonexistent/syrd405/atlas.json', 'runner': 'RUNNER'}], ['_board_system_unit_action', ['CONFIG', 'stop'], {'runner': 'RUNNER'}]]},
    'suspend:fails window,sessions': {'answer': ['the window would not close', 'not every atlas session could be stopped'], 'said': ['stopped listener: atlas-listener.service', 'stopped board: atlas-board.service'], 'stdout': '', 'calls': [['close_presentation_window', ['CONFIG'], {'config_path': '/nonexistent/syrd405/atlas.json', 'gui_user': 'syrd405-viewer', 'print_func': 'SAY', 'proc_root': '/nonexistent/syrd405/proc', 'signaller': 'SIGNALLER'}], ['stop_project', ['CONFIG'], {'print_func': 'SAY', 'runner': 'RUNNER'}], ['contain_residual_project_processes', ['CONFIG'], {'print_func': 'SAY', 'proc_root': '/nonexistent/syrd405/proc', 'signaller': 'SIGNALLER'}], ['stop_owner_listener', ['CONFIG'], {'config_path': '/nonexistent/syrd405/atlas.json', 'runner': 'RUNNER'}], ['_listener_user_unit', ['CONFIG'], {}], ['say'], ['_board_system_unit_action', ['CONFIG', 'stop'], {'runner': 'RUNNER'}], ['_board_system_unit', ['CONFIG'], {}], ['say']]},
    'suspend:fails window,sessions,board': {'answer': ['the window would not close', 'not every atlas session could be stopped', 'the board would not stop'], 'said': ['stopped listener: atlas-listener.service'], 'stdout': '', 'calls': [['close_presentation_window', ['CONFIG'], {'config_path': '/nonexistent/syrd405/atlas.json', 'gui_user': 'syrd405-viewer', 'print_func': 'SAY', 'proc_root': '/nonexistent/syrd405/proc', 'signaller': 'SIGNALLER'}], ['stop_project', ['CONFIG'], {'print_func': 'SAY', 'runner': 'RUNNER'}], ['contain_residual_project_processes', ['CONFIG'], {'print_func': 'SAY', 'proc_root': '/nonexistent/syrd405/proc', 'signaller': 'SIGNALLER'}], ['stop_owner_listener', ['CONFIG'], {'config_path': '/nonexistent/syrd405/atlas.json', 'runner': 'RUNNER'}], ['_listener_user_unit', ['CONFIG'], {}], ['say'], ['_board_system_unit_action', ['CONFIG', 'stop'], {'runner': 'RUNNER'}]]},
    'suspend:fails window,sessions,listener': {'answer': ['the window would not close', 'not every atlas session could be stopped', 'the listener would not stop'], 'said': ['stopped board: atlas-board.service'], 'stdout': '', 'calls': [['close_presentation_window', ['CONFIG'], {'config_path': '/nonexistent/syrd405/atlas.json', 'gui_user': 'syrd405-viewer', 'print_func': 'SAY', 'proc_root': '/nonexistent/syrd405/proc', 'signaller': 'SIGNALLER'}], ['stop_project', ['CONFIG'], {'print_func': 'SAY', 'runner': 'RUNNER'}], ['contain_residual_project_processes', ['CONFIG'], {'print_func': 'SAY', 'proc_root': '/nonexistent/syrd405/proc', 'signaller': 'SIGNALLER'}], ['stop_owner_listener', ['CONFIG'], {'config_path': '/nonexistent/syrd405/atlas.json', 'runner': 'RUNNER'}], ['_board_system_unit_action', ['CONFIG', 'stop'], {'runner': 'RUNNER'}], ['_board_system_unit', ['CONFIG'], {}], ['say']]},
    'suspend:fails window,sessions,listener,board': {'answer': ['the window would not close', 'not every atlas session could be stopped', 'the listener would not stop', 'the board would not stop'], 'said': [], 'stdout': '', 'calls': [['close_presentation_window', ['CONFIG'], {'config_path': '/nonexistent/syrd405/atlas.json', 'gui_user': 'syrd405-viewer', 'print_func': 'SAY', 'proc_root': '/nonexistent/syrd405/proc', 'signaller': 'SIGNALLER'}], ['stop_project', ['CONFIG'], {'print_func': 'SAY', 'runner': 'RUNNER'}], ['contain_residual_project_processes', ['CONFIG'], {'print_func': 'SAY', 'proc_root': '/nonexistent/syrd405/proc', 'signaller': 'SIGNALLER'}], ['stop_owner_listener', ['CONFIG'], {'config_path': '/nonexistent/syrd405/atlas.json', 'runner': 'RUNNER'}], ['_board_system_unit_action', ['CONFIG', 'stop'], {'runner': 'RUNNER'}]]},
    'suspend:fails window,sessions,residual': {'answer': ['the window would not close', 'not every atlas session could be stopped', 'pid 41 escaped'], 'said': ['stopped listener: atlas-listener.service', 'stopped board: atlas-board.service'], 'stdout': '', 'calls': [['close_presentation_window', ['CONFIG'], {'config_path': '/nonexistent/syrd405/atlas.json', 'gui_user': 'syrd405-viewer', 'print_func': 'SAY', 'proc_root': '/nonexistent/syrd405/proc', 'signaller': 'SIGNALLER'}], ['stop_project', ['CONFIG'], {'print_func': 'SAY', 'runner': 'RUNNER'}], ['contain_residual_project_processes', ['CONFIG'], {'print_func': 'SAY', 'proc_root': '/nonexistent/syrd405/proc', 'signaller': 'SIGNALLER'}], ['stop_owner_listener', ['CONFIG'], {'config_path': '/nonexistent/syrd405/atlas.json', 'runner': 'RUNNER'}], ['_listener_user_unit', ['CONFIG'], {}], ['say'], ['_board_system_unit_action', ['CONFIG', 'stop'], {'runner': 'RUNNER'}], ['_board_system_unit', ['CONFIG'], {}], ['say']]},
    'suspend:fails window,sessions,residual,board': {'answer': ['the window would not close', 'not every atlas session could be stopped', 'pid 41 escaped', 'the board would not stop'], 'said': ['stopped listener: atlas-listener.service'], 'stdout': '', 'calls': [['close_presentation_window', ['CONFIG'], {'config_path': '/nonexistent/syrd405/atlas.json', 'gui_user': 'syrd405-viewer', 'print_func': 'SAY', 'proc_root': '/nonexistent/syrd405/proc', 'signaller': 'SIGNALLER'}], ['stop_project', ['CONFIG'], {'print_func': 'SAY', 'runner': 'RUNNER'}], ['contain_residual_project_processes', ['CONFIG'], {'print_func': 'SAY', 'proc_root': '/nonexistent/syrd405/proc', 'signaller': 'SIGNALLER'}], ['stop_owner_listener', ['CONFIG'], {'config_path': '/nonexistent/syrd405/atlas.json', 'runner': 'RUNNER'}], ['_listener_user_unit', ['CONFIG'], {}], ['say'], ['_board_system_unit_action', ['CONFIG', 'stop'], {'runner': 'RUNNER'}]]},
    'suspend:fails window,sessions,residual,listener': {'answer': ['the window would not close', 'not every atlas session could be stopped', 'pid 41 escaped', 'the listener would not stop'], 'said': ['stopped board: atlas-board.service'], 'stdout': '', 'calls': [['close_presentation_window', ['CONFIG'], {'config_path': '/nonexistent/syrd405/atlas.json', 'gui_user': 'syrd405-viewer', 'print_func': 'SAY', 'proc_root': '/nonexistent/syrd405/proc', 'signaller': 'SIGNALLER'}], ['stop_project', ['CONFIG'], {'print_func': 'SAY', 'runner': 'RUNNER'}], ['contain_residual_project_processes', ['CONFIG'], {'print_func': 'SAY', 'proc_root': '/nonexistent/syrd405/proc', 'signaller': 'SIGNALLER'}], ['stop_owner_listener', ['CONFIG'], {'config_path': '/nonexistent/syrd405/atlas.json', 'runner': 'RUNNER'}], ['_board_system_unit_action', ['CONFIG', 'stop'], {'runner': 'RUNNER'}], ['_board_system_unit', ['CONFIG'], {}], ['say']]},
    'suspend:fails window,sessions,residual,listener,board': {'answer': ['the window would not close', 'not every atlas session could be stopped', 'pid 41 escaped', 'the listener would not stop', 'the board would not stop'], 'said': [], 'stdout': '', 'calls': [['close_presentation_window', ['CONFIG'], {'config_path': '/nonexistent/syrd405/atlas.json', 'gui_user': 'syrd405-viewer', 'print_func': 'SAY', 'proc_root': '/nonexistent/syrd405/proc', 'signaller': 'SIGNALLER'}], ['stop_project', ['CONFIG'], {'print_func': 'SAY', 'runner': 'RUNNER'}], ['contain_residual_project_processes', ['CONFIG'], {'print_func': 'SAY', 'proc_root': '/nonexistent/syrd405/proc', 'signaller': 'SIGNALLER'}], ['stop_owner_listener', ['CONFIG'], {'config_path': '/nonexistent/syrd405/atlas.json', 'runner': 'RUNNER'}], ['_board_system_unit_action', ['CONFIG', 'stop'], {'runner': 'RUNNER'}]]},
    'suspend:defaults': {'answer': [], 'said': [], 'stdout': 'stopped listener: atlas-listener.service\nstopped board: atlas-board.service\n', 'calls': [['close_presentation_window', ['CONFIG'], {'config_path': '/nonexistent/syrd405/atlas.json', 'gui_user': '', 'print_func': 'print', 'proc_root': None, 'signaller': 'os.kill'}], ['stop_project', ['CONFIG'], {'print_func': 'print', 'runner': 'subprocess.run'}], ['contain_residual_project_processes', ['CONFIG'], {'print_func': 'print', 'proc_root': None, 'signaller': 'os.kill'}], ['stop_owner_listener', ['CONFIG'], {'config_path': '/nonexistent/syrd405/atlas.json', 'runner': 'subprocess.run'}], ['_listener_user_unit', ['CONFIG'], {}], ['_board_system_unit_action', ['CONFIG', 'stop'], {'runner': 'subprocess.run'}], ['_board_system_unit', ['CONFIG'], {}]]},
    'suspend:defaults, all failing': {'answer': ['w', 'not every atlas session could be stopped', 'r', 'l', 'b'], 'said': [], 'stdout': '', 'calls': [['close_presentation_window', ['CONFIG'], {'config_path': '/nonexistent/syrd405/atlas.json', 'gui_user': '', 'print_func': 'print', 'proc_root': None, 'signaller': 'os.kill'}], ['stop_project', ['CONFIG'], {'print_func': 'print', 'runner': 'subprocess.run'}], ['contain_residual_project_processes', ['CONFIG'], {'print_func': 'print', 'proc_root': None, 'signaller': 'os.kill'}], ['stop_owner_listener', ['CONFIG'], {'config_path': '/nonexistent/syrd405/atlas.json', 'runner': 'subprocess.run'}], ['_board_system_unit_action', ['CONFIG', 'stop'], {'runner': 'subprocess.run'}]]},
    'resume:staging ok; board active; start ok; then up; listener active; listener start ok': {'answer': [], 'said': ['already running board: atlas-board.service', 'started board: atlas-board.service', 'already running listener: atlas-listener.service'], 'stdout': '', 'calls': [['ensure_staged_role_tooling', ['CONFIG'], {'print_func': 'SAY', 'runner': 'RUNNER'}], ['board_system_unit_is_active', ['CONFIG'], {'runner': 'RUNNER'}], ['_board_system_unit', ['CONFIG'], {}], ['say'], ['board_system_unit_is_active', ['CONFIG'], {'runner': 'RUNNER'}], ['_board_system_unit', ['CONFIG'], {}], ['say'], ['capture_listener_state', ['CONFIG'], {'config_path': '/nonexistent/syrd405/atlas.json', 'runner': 'RUNNER'}], ['_listener_user_unit', ['CONFIG'], {}], ['say']]},
    'resume:staging ok; board active; start ok; then up; listener active; listener start fails': {'answer': [], 'said': ['already running board: atlas-board.service', 'started board: atlas-board.service', 'already running listener: atlas-listener.service'], 'stdout': '', 'calls': [['ensure_staged_role_tooling', ['CONFIG'], {'print_func': 'SAY', 'runner': 'RUNNER'}], ['board_system_unit_is_active', ['CONFIG'], {'runner': 'RUNNER'}], ['_board_system_unit', ['CONFIG'], {}], ['say'], ['board_system_unit_is_active', ['CONFIG'], {'runner': 'RUNNER'}], ['_board_system_unit', ['CONFIG'], {}], ['say'], ['capture_listener_state', ['CONFIG'], {'config_path': '/nonexistent/syrd405/atlas.json', 'runner': 'RUNNER'}], ['_listener_user_unit', ['CONFIG'], {}], ['say']]},
    'resume:staging ok; board active; start ok; then up; listener inactive; listener start ok': {'answer': [], 'said': ['already running board: atlas-board.service', 'started board: atlas-board.service', 'started listener: atlas-listener.service'], 'stdout': '', 'calls': [['ensure_staged_role_tooling', ['CONFIG'], {'print_func': 'SAY', 'runner': 'RUNNER'}], ['board_system_unit_is_active', ['CONFIG'], {'runner': 'RUNNER'}], ['_board_system_unit', ['CONFIG'], {}], ['say'], ['board_system_unit_is_active', ['CONFIG'], {'runner': 'RUNNER'}], ['_board_system_unit', ['CONFIG'], {}], ['say'], ['capture_listener_state', ['CONFIG'], {'config_path': '/nonexistent/syrd405/atlas.json', 'runner': 'RUNNER'}], ['start_owner_listener', ['CONFIG'], {'config_path': '/nonexistent/syrd405/atlas.json', 'runner': 'RUNNER'}], ['_listener_user_unit', ['CONFIG'], {}], ['say']]},
    'resume:staging ok; board active; start ok; then up; listener inactive; listener start fails': {'answer': ['the listener would not start', "atlas's board is up but its listener is not; its roles would run without notifications, so no session was started"], 'said': ['already running board: atlas-board.service', 'started board: atlas-board.service'], 'stdout': '', 'calls': [['ensure_staged_role_tooling', ['CONFIG'], {'print_func': 'SAY', 'runner': 'RUNNER'}], ['board_system_unit_is_active', ['CONFIG'], {'runner': 'RUNNER'}], ['_board_system_unit', ['CONFIG'], {}], ['say'], ['board_system_unit_is_active', ['CONFIG'], {'runner': 'RUNNER'}], ['_board_system_unit', ['CONFIG'], {}], ['say'], ['capture_listener_state', ['CONFIG'], {'config_path': '/nonexistent/syrd405/atlas.json', 'runner': 'RUNNER'}], ['start_owner_listener', ['CONFIG'], {'config_path': '/nonexistent/syrd405/atlas.json', 'runner': 'RUNNER'}]]},
    'resume:staging ok; board active; start ok; then up; listener failed; listener start ok': {'answer': [], 'said': ['already running board: atlas-board.service', 'started board: atlas-board.service', 'started listener: atlas-listener.service'], 'stdout': '', 'calls': [['ensure_staged_role_tooling', ['CONFIG'], {'print_func': 'SAY', 'runner': 'RUNNER'}], ['board_system_unit_is_active', ['CONFIG'], {'runner': 'RUNNER'}], ['_board_system_unit', ['CONFIG'], {}], ['say'], ['board_system_unit_is_active', ['CONFIG'], {'runner': 'RUNNER'}], ['_board_system_unit', ['CONFIG'], {}], ['say'], ['capture_listener_state', ['CONFIG'], {'config_path': '/nonexistent/syrd405/atlas.json', 'runner': 'RUNNER'}], ['start_owner_listener', ['CONFIG'], {'config_path': '/nonexistent/syrd405/atlas.json', 'runner': 'RUNNER'}], ['_listener_user_unit', ['CONFIG'], {}], ['say']]},
    'resume:staging ok; board active; start ok; then up; listener failed; listener start fails': {'answer': ['the listener would not start', "atlas's board is up but its listener is not; its roles would run without notifications, so no session was started"], 'said': ['already running board: atlas-board.service', 'started board: atlas-board.service'], 'stdout': '', 'calls': [['ensure_staged_role_tooling', ['CONFIG'], {'print_func': 'SAY', 'runner': 'RUNNER'}], ['board_system_unit_is_active', ['CONFIG'], {'runner': 'RUNNER'}], ['_board_system_unit', ['CONFIG'], {}], ['say'], ['board_system_unit_is_active', ['CONFIG'], {'runner': 'RUNNER'}], ['_board_system_unit', ['CONFIG'], {}], ['say'], ['capture_listener_state', ['CONFIG'], {'config_path': '/nonexistent/syrd405/atlas.json', 'runner': 'RUNNER'}], ['start_owner_listener', ['CONFIG'], {'config_path': '/nonexistent/syrd405/atlas.json', 'runner': 'RUNNER'}]]},
    'resume:staging ok; board active; start ok; then down; listener active; listener start ok': {'answer': ['atlas-board.service did not come up; nothing after it was started'], 'said': ['already running board: atlas-board.service'], 'stdout': '', 'calls': [['ensure_staged_role_tooling', ['CONFIG'], {'print_func': 'SAY', 'runner': 'RUNNER'}], ['board_system_unit_is_active', ['CONFIG'], {'runner': 'RUNNER'}], ['_board_system_unit', ['CONFIG'], {}], ['say'], ['board_system_unit_is_active', ['CONFIG'], {'runner': 'RUNNER'}], ['_board_system_unit', ['CONFIG'], {}]]},
    'resume:staging ok; board active; start ok; then down; listener active; listener start fails': {'answer': ['atlas-board.service did not come up; nothing after it was started'], 'said': ['already running board: atlas-board.service'], 'stdout': '', 'calls': [['ensure_staged_role_tooling', ['CONFIG'], {'print_func': 'SAY', 'runner': 'RUNNER'}], ['board_system_unit_is_active', ['CONFIG'], {'runner': 'RUNNER'}], ['_board_system_unit', ['CONFIG'], {}], ['say'], ['board_system_unit_is_active', ['CONFIG'], {'runner': 'RUNNER'}], ['_board_system_unit', ['CONFIG'], {}]]},
    'resume:staging ok; board active; start ok; then down; listener inactive; listener start ok': {'answer': ['atlas-board.service did not come up; nothing after it was started'], 'said': ['already running board: atlas-board.service'], 'stdout': '', 'calls': [['ensure_staged_role_tooling', ['CONFIG'], {'print_func': 'SAY', 'runner': 'RUNNER'}], ['board_system_unit_is_active', ['CONFIG'], {'runner': 'RUNNER'}], ['_board_system_unit', ['CONFIG'], {}], ['say'], ['board_system_unit_is_active', ['CONFIG'], {'runner': 'RUNNER'}], ['_board_system_unit', ['CONFIG'], {}]]},
    'resume:staging ok; board active; start ok; then down; listener inactive; listener start fails': {'answer': ['atlas-board.service did not come up; nothing after it was started'], 'said': ['already running board: atlas-board.service'], 'stdout': '', 'calls': [['ensure_staged_role_tooling', ['CONFIG'], {'print_func': 'SAY', 'runner': 'RUNNER'}], ['board_system_unit_is_active', ['CONFIG'], {'runner': 'RUNNER'}], ['_board_system_unit', ['CONFIG'], {}], ['say'], ['board_system_unit_is_active', ['CONFIG'], {'runner': 'RUNNER'}], ['_board_system_unit', ['CONFIG'], {}]]},
    'resume:staging ok; board active; start ok; then down; listener failed; listener start ok': {'answer': ['atlas-board.service did not come up; nothing after it was started'], 'said': ['already running board: atlas-board.service'], 'stdout': '', 'calls': [['ensure_staged_role_tooling', ['CONFIG'], {'print_func': 'SAY', 'runner': 'RUNNER'}], ['board_system_unit_is_active', ['CONFIG'], {'runner': 'RUNNER'}], ['_board_system_unit', ['CONFIG'], {}], ['say'], ['board_system_unit_is_active', ['CONFIG'], {'runner': 'RUNNER'}], ['_board_system_unit', ['CONFIG'], {}]]},
    'resume:staging ok; board active; start ok; then down; listener failed; listener start fails': {'answer': ['atlas-board.service did not come up; nothing after it was started'], 'said': ['already running board: atlas-board.service'], 'stdout': '', 'calls': [['ensure_staged_role_tooling', ['CONFIG'], {'print_func': 'SAY', 'runner': 'RUNNER'}], ['board_system_unit_is_active', ['CONFIG'], {'runner': 'RUNNER'}], ['_board_system_unit', ['CONFIG'], {}], ['say'], ['board_system_unit_is_active', ['CONFIG'], {'runner': 'RUNNER'}], ['_board_system_unit', ['CONFIG'], {}]]},
    'resume:staging ok; board active; start fails; then up; listener active; listener start ok': {'answer': [], 'said': ['already running board: atlas-board.service', 'started board: atlas-board.service', 'already running listener: atlas-listener.service'], 'stdout': '', 'calls': [['ensure_staged_role_tooling', ['CONFIG'], {'print_func': 'SAY', 'runner': 'RUNNER'}], ['board_system_unit_is_active', ['CONFIG'], {'runner': 'RUNNER'}], ['_board_system_unit', ['CONFIG'], {}], ['say'], ['board_system_unit_is_active', ['CONFIG'], {'runner': 'RUNNER'}], ['_board_system_unit', ['CONFIG'], {}], ['say'], ['capture_listener_state', ['CONFIG'], {'config_path': '/nonexistent/syrd405/atlas.json', 'runner': 'RUNNER'}], ['_listener_user_unit', ['CONFIG'], {}], ['say']]},
    'resume:staging ok; board active; start fails; then up; listener active; listener start fails': {'answer': [], 'said': ['already running board: atlas-board.service', 'started board: atlas-board.service', 'already running listener: atlas-listener.service'], 'stdout': '', 'calls': [['ensure_staged_role_tooling', ['CONFIG'], {'print_func': 'SAY', 'runner': 'RUNNER'}], ['board_system_unit_is_active', ['CONFIG'], {'runner': 'RUNNER'}], ['_board_system_unit', ['CONFIG'], {}], ['say'], ['board_system_unit_is_active', ['CONFIG'], {'runner': 'RUNNER'}], ['_board_system_unit', ['CONFIG'], {}], ['say'], ['capture_listener_state', ['CONFIG'], {'config_path': '/nonexistent/syrd405/atlas.json', 'runner': 'RUNNER'}], ['_listener_user_unit', ['CONFIG'], {}], ['say']]},
    'resume:staging ok; board active; start fails; then up; listener inactive; listener start ok': {'answer': [], 'said': ['already running board: atlas-board.service', 'started board: atlas-board.service', 'started listener: atlas-listener.service'], 'stdout': '', 'calls': [['ensure_staged_role_tooling', ['CONFIG'], {'print_func': 'SAY', 'runner': 'RUNNER'}], ['board_system_unit_is_active', ['CONFIG'], {'runner': 'RUNNER'}], ['_board_system_unit', ['CONFIG'], {}], ['say'], ['board_system_unit_is_active', ['CONFIG'], {'runner': 'RUNNER'}], ['_board_system_unit', ['CONFIG'], {}], ['say'], ['capture_listener_state', ['CONFIG'], {'config_path': '/nonexistent/syrd405/atlas.json', 'runner': 'RUNNER'}], ['start_owner_listener', ['CONFIG'], {'config_path': '/nonexistent/syrd405/atlas.json', 'runner': 'RUNNER'}], ['_listener_user_unit', ['CONFIG'], {}], ['say']]},
    'resume:staging ok; board active; start fails; then up; listener inactive; listener start fails': {'answer': ['the listener would not start', "atlas's board is up but its listener is not; its roles would run without notifications, so no session was started"], 'said': ['already running board: atlas-board.service', 'started board: atlas-board.service'], 'stdout': '', 'calls': [['ensure_staged_role_tooling', ['CONFIG'], {'print_func': 'SAY', 'runner': 'RUNNER'}], ['board_system_unit_is_active', ['CONFIG'], {'runner': 'RUNNER'}], ['_board_system_unit', ['CONFIG'], {}], ['say'], ['board_system_unit_is_active', ['CONFIG'], {'runner': 'RUNNER'}], ['_board_system_unit', ['CONFIG'], {}], ['say'], ['capture_listener_state', ['CONFIG'], {'config_path': '/nonexistent/syrd405/atlas.json', 'runner': 'RUNNER'}], ['start_owner_listener', ['CONFIG'], {'config_path': '/nonexistent/syrd405/atlas.json', 'runner': 'RUNNER'}]]},
    'resume:staging ok; board active; start fails; then up; listener failed; listener start ok': {'answer': [], 'said': ['already running board: atlas-board.service', 'started board: atlas-board.service', 'started listener: atlas-listener.service'], 'stdout': '', 'calls': [['ensure_staged_role_tooling', ['CONFIG'], {'print_func': 'SAY', 'runner': 'RUNNER'}], ['board_system_unit_is_active', ['CONFIG'], {'runner': 'RUNNER'}], ['_board_system_unit', ['CONFIG'], {}], ['say'], ['board_system_unit_is_active', ['CONFIG'], {'runner': 'RUNNER'}], ['_board_system_unit', ['CONFIG'], {}], ['say'], ['capture_listener_state', ['CONFIG'], {'config_path': '/nonexistent/syrd405/atlas.json', 'runner': 'RUNNER'}], ['start_owner_listener', ['CONFIG'], {'config_path': '/nonexistent/syrd405/atlas.json', 'runner': 'RUNNER'}], ['_listener_user_unit', ['CONFIG'], {}], ['say']]},
    'resume:staging ok; board active; start fails; then up; listener failed; listener start fails': {'answer': ['the listener would not start', "atlas's board is up but its listener is not; its roles would run without notifications, so no session was started"], 'said': ['already running board: atlas-board.service', 'started board: atlas-board.service'], 'stdout': '', 'calls': [['ensure_staged_role_tooling', ['CONFIG'], {'print_func': 'SAY', 'runner': 'RUNNER'}], ['board_system_unit_is_active', ['CONFIG'], {'runner': 'RUNNER'}], ['_board_system_unit', ['CONFIG'], {}], ['say'], ['board_system_unit_is_active', ['CONFIG'], {'runner': 'RUNNER'}], ['_board_system_unit', ['CONFIG'], {}], ['say'], ['capture_listener_state', ['CONFIG'], {'config_path': '/nonexistent/syrd405/atlas.json', 'runner': 'RUNNER'}], ['start_owner_listener', ['CONFIG'], {'config_path': '/nonexistent/syrd405/atlas.json', 'runner': 'RUNNER'}]]},
    'resume:staging ok; board active; start fails; then down; listener active; listener start ok': {'answer': ['atlas-board.service did not come up; nothing after it was started'], 'said': ['already running board: atlas-board.service'], 'stdout': '', 'calls': [['ensure_staged_role_tooling', ['CONFIG'], {'print_func': 'SAY', 'runner': 'RUNNER'}], ['board_system_unit_is_active', ['CONFIG'], {'runner': 'RUNNER'}], ['_board_system_unit', ['CONFIG'], {}], ['say'], ['board_system_unit_is_active', ['CONFIG'], {'runner': 'RUNNER'}], ['_board_system_unit', ['CONFIG'], {}]]},
    'resume:staging ok; board active; start fails; then down; listener active; listener start fails': {'answer': ['atlas-board.service did not come up; nothing after it was started'], 'said': ['already running board: atlas-board.service'], 'stdout': '', 'calls': [['ensure_staged_role_tooling', ['CONFIG'], {'print_func': 'SAY', 'runner': 'RUNNER'}], ['board_system_unit_is_active', ['CONFIG'], {'runner': 'RUNNER'}], ['_board_system_unit', ['CONFIG'], {}], ['say'], ['board_system_unit_is_active', ['CONFIG'], {'runner': 'RUNNER'}], ['_board_system_unit', ['CONFIG'], {}]]},
    'resume:staging ok; board active; start fails; then down; listener inactive; listener start ok': {'answer': ['atlas-board.service did not come up; nothing after it was started'], 'said': ['already running board: atlas-board.service'], 'stdout': '', 'calls': [['ensure_staged_role_tooling', ['CONFIG'], {'print_func': 'SAY', 'runner': 'RUNNER'}], ['board_system_unit_is_active', ['CONFIG'], {'runner': 'RUNNER'}], ['_board_system_unit', ['CONFIG'], {}], ['say'], ['board_system_unit_is_active', ['CONFIG'], {'runner': 'RUNNER'}], ['_board_system_unit', ['CONFIG'], {}]]},
    'resume:staging ok; board active; start fails; then down; listener inactive; listener start fails': {'answer': ['atlas-board.service did not come up; nothing after it was started'], 'said': ['already running board: atlas-board.service'], 'stdout': '', 'calls': [['ensure_staged_role_tooling', ['CONFIG'], {'print_func': 'SAY', 'runner': 'RUNNER'}], ['board_system_unit_is_active', ['CONFIG'], {'runner': 'RUNNER'}], ['_board_system_unit', ['CONFIG'], {}], ['say'], ['board_system_unit_is_active', ['CONFIG'], {'runner': 'RUNNER'}], ['_board_system_unit', ['CONFIG'], {}]]},
    'resume:staging ok; board active; start fails; then down; listener failed; listener start ok': {'answer': ['atlas-board.service did not come up; nothing after it was started'], 'said': ['already running board: atlas-board.service'], 'stdout': '', 'calls': [['ensure_staged_role_tooling', ['CONFIG'], {'print_func': 'SAY', 'runner': 'RUNNER'}], ['board_system_unit_is_active', ['CONFIG'], {'runner': 'RUNNER'}], ['_board_system_unit', ['CONFIG'], {}], ['say'], ['board_system_unit_is_active', ['CONFIG'], {'runner': 'RUNNER'}], ['_board_system_unit', ['CONFIG'], {}]]},
    'resume:staging ok; board active; start fails; then down; listener failed; listener start fails': {'answer': ['atlas-board.service did not come up; nothing after it was started'], 'said': ['already running board: atlas-board.service'], 'stdout': '', 'calls': [['ensure_staged_role_tooling', ['CONFIG'], {'print_func': 'SAY', 'runner': 'RUNNER'}], ['board_system_unit_is_active', ['CONFIG'], {'runner': 'RUNNER'}], ['_board_system_unit', ['CONFIG'], {}], ['say'], ['board_system_unit_is_active', ['CONFIG'], {'runner': 'RUNNER'}], ['_board_system_unit', ['CONFIG'], {}]]},
    'resume:staging ok; board inactive; start ok; then up; listener active; listener start ok': {'answer': [], 'said': ['started board: atlas-board.service', 'already running listener: atlas-listener.service'], 'stdout': '', 'calls': [['ensure_staged_role_tooling', ['CONFIG'], {'print_func': 'SAY', 'runner': 'RUNNER'}], ['board_system_unit_is_active', ['CONFIG'], {'runner': 'RUNNER'}], ['_board_system_unit_action', ['CONFIG', 'start'], {'runner': 'RUNNER'}], ['board_system_unit_is_active', ['CONFIG'], {'runner': 'RUNNER'}], ['_board_system_unit', ['CONFIG'], {}], ['say'], ['capture_listener_state', ['CONFIG'], {'config_path': '/nonexistent/syrd405/atlas.json', 'runner': 'RUNNER'}], ['_listener_user_unit', ['CONFIG'], {}], ['say']]},
    'resume:staging ok; board inactive; start ok; then up; listener active; listener start fails': {'answer': [], 'said': ['started board: atlas-board.service', 'already running listener: atlas-listener.service'], 'stdout': '', 'calls': [['ensure_staged_role_tooling', ['CONFIG'], {'print_func': 'SAY', 'runner': 'RUNNER'}], ['board_system_unit_is_active', ['CONFIG'], {'runner': 'RUNNER'}], ['_board_system_unit_action', ['CONFIG', 'start'], {'runner': 'RUNNER'}], ['board_system_unit_is_active', ['CONFIG'], {'runner': 'RUNNER'}], ['_board_system_unit', ['CONFIG'], {}], ['say'], ['capture_listener_state', ['CONFIG'], {'config_path': '/nonexistent/syrd405/atlas.json', 'runner': 'RUNNER'}], ['_listener_user_unit', ['CONFIG'], {}], ['say']]},
    'resume:staging ok; board inactive; start ok; then up; listener inactive; listener start ok': {'answer': [], 'said': ['started board: atlas-board.service', 'started listener: atlas-listener.service'], 'stdout': '', 'calls': [['ensure_staged_role_tooling', ['CONFIG'], {'print_func': 'SAY', 'runner': 'RUNNER'}], ['board_system_unit_is_active', ['CONFIG'], {'runner': 'RUNNER'}], ['_board_system_unit_action', ['CONFIG', 'start'], {'runner': 'RUNNER'}], ['board_system_unit_is_active', ['CONFIG'], {'runner': 'RUNNER'}], ['_board_system_unit', ['CONFIG'], {}], ['say'], ['capture_listener_state', ['CONFIG'], {'config_path': '/nonexistent/syrd405/atlas.json', 'runner': 'RUNNER'}], ['start_owner_listener', ['CONFIG'], {'config_path': '/nonexistent/syrd405/atlas.json', 'runner': 'RUNNER'}], ['_listener_user_unit', ['CONFIG'], {}], ['say']]},
    'resume:staging ok; board inactive; start ok; then up; listener inactive; listener start fails': {'answer': ['the listener would not start', "atlas's board is up but its listener is not; its roles would run without notifications, so no session was started"], 'said': ['started board: atlas-board.service'], 'stdout': '', 'calls': [['ensure_staged_role_tooling', ['CONFIG'], {'print_func': 'SAY', 'runner': 'RUNNER'}], ['board_system_unit_is_active', ['CONFIG'], {'runner': 'RUNNER'}], ['_board_system_unit_action', ['CONFIG', 'start'], {'runner': 'RUNNER'}], ['board_system_unit_is_active', ['CONFIG'], {'runner': 'RUNNER'}], ['_board_system_unit', ['CONFIG'], {}], ['say'], ['capture_listener_state', ['CONFIG'], {'config_path': '/nonexistent/syrd405/atlas.json', 'runner': 'RUNNER'}], ['start_owner_listener', ['CONFIG'], {'config_path': '/nonexistent/syrd405/atlas.json', 'runner': 'RUNNER'}]]},
    'resume:staging ok; board inactive; start ok; then up; listener failed; listener start ok': {'answer': [], 'said': ['started board: atlas-board.service', 'started listener: atlas-listener.service'], 'stdout': '', 'calls': [['ensure_staged_role_tooling', ['CONFIG'], {'print_func': 'SAY', 'runner': 'RUNNER'}], ['board_system_unit_is_active', ['CONFIG'], {'runner': 'RUNNER'}], ['_board_system_unit_action', ['CONFIG', 'start'], {'runner': 'RUNNER'}], ['board_system_unit_is_active', ['CONFIG'], {'runner': 'RUNNER'}], ['_board_system_unit', ['CONFIG'], {}], ['say'], ['capture_listener_state', ['CONFIG'], {'config_path': '/nonexistent/syrd405/atlas.json', 'runner': 'RUNNER'}], ['start_owner_listener', ['CONFIG'], {'config_path': '/nonexistent/syrd405/atlas.json', 'runner': 'RUNNER'}], ['_listener_user_unit', ['CONFIG'], {}], ['say']]},
    'resume:staging ok; board inactive; start ok; then up; listener failed; listener start fails': {'answer': ['the listener would not start', "atlas's board is up but its listener is not; its roles would run without notifications, so no session was started"], 'said': ['started board: atlas-board.service'], 'stdout': '', 'calls': [['ensure_staged_role_tooling', ['CONFIG'], {'print_func': 'SAY', 'runner': 'RUNNER'}], ['board_system_unit_is_active', ['CONFIG'], {'runner': 'RUNNER'}], ['_board_system_unit_action', ['CONFIG', 'start'], {'runner': 'RUNNER'}], ['board_system_unit_is_active', ['CONFIG'], {'runner': 'RUNNER'}], ['_board_system_unit', ['CONFIG'], {}], ['say'], ['capture_listener_state', ['CONFIG'], {'config_path': '/nonexistent/syrd405/atlas.json', 'runner': 'RUNNER'}], ['start_owner_listener', ['CONFIG'], {'config_path': '/nonexistent/syrd405/atlas.json', 'runner': 'RUNNER'}]]},
    'resume:staging ok; board inactive; start ok; then down; listener active; listener start ok': {'answer': ['atlas-board.service did not come up; nothing after it was started'], 'said': [], 'stdout': '', 'calls': [['ensure_staged_role_tooling', ['CONFIG'], {'print_func': 'SAY', 'runner': 'RUNNER'}], ['board_system_unit_is_active', ['CONFIG'], {'runner': 'RUNNER'}], ['_board_system_unit_action', ['CONFIG', 'start'], {'runner': 'RUNNER'}], ['board_system_unit_is_active', ['CONFIG'], {'runner': 'RUNNER'}], ['_board_system_unit', ['CONFIG'], {}]]},
    'resume:staging ok; board inactive; start ok; then down; listener active; listener start fails': {'answer': ['atlas-board.service did not come up; nothing after it was started'], 'said': [], 'stdout': '', 'calls': [['ensure_staged_role_tooling', ['CONFIG'], {'print_func': 'SAY', 'runner': 'RUNNER'}], ['board_system_unit_is_active', ['CONFIG'], {'runner': 'RUNNER'}], ['_board_system_unit_action', ['CONFIG', 'start'], {'runner': 'RUNNER'}], ['board_system_unit_is_active', ['CONFIG'], {'runner': 'RUNNER'}], ['_board_system_unit', ['CONFIG'], {}]]},
    'resume:staging ok; board inactive; start ok; then down; listener inactive; listener start ok': {'answer': ['atlas-board.service did not come up; nothing after it was started'], 'said': [], 'stdout': '', 'calls': [['ensure_staged_role_tooling', ['CONFIG'], {'print_func': 'SAY', 'runner': 'RUNNER'}], ['board_system_unit_is_active', ['CONFIG'], {'runner': 'RUNNER'}], ['_board_system_unit_action', ['CONFIG', 'start'], {'runner': 'RUNNER'}], ['board_system_unit_is_active', ['CONFIG'], {'runner': 'RUNNER'}], ['_board_system_unit', ['CONFIG'], {}]]},
    'resume:staging ok; board inactive; start ok; then down; listener inactive; listener start fails': {'answer': ['atlas-board.service did not come up; nothing after it was started'], 'said': [], 'stdout': '', 'calls': [['ensure_staged_role_tooling', ['CONFIG'], {'print_func': 'SAY', 'runner': 'RUNNER'}], ['board_system_unit_is_active', ['CONFIG'], {'runner': 'RUNNER'}], ['_board_system_unit_action', ['CONFIG', 'start'], {'runner': 'RUNNER'}], ['board_system_unit_is_active', ['CONFIG'], {'runner': 'RUNNER'}], ['_board_system_unit', ['CONFIG'], {}]]},
    'resume:staging ok; board inactive; start ok; then down; listener failed; listener start ok': {'answer': ['atlas-board.service did not come up; nothing after it was started'], 'said': [], 'stdout': '', 'calls': [['ensure_staged_role_tooling', ['CONFIG'], {'print_func': 'SAY', 'runner': 'RUNNER'}], ['board_system_unit_is_active', ['CONFIG'], {'runner': 'RUNNER'}], ['_board_system_unit_action', ['CONFIG', 'start'], {'runner': 'RUNNER'}], ['board_system_unit_is_active', ['CONFIG'], {'runner': 'RUNNER'}], ['_board_system_unit', ['CONFIG'], {}]]},
    'resume:staging ok; board inactive; start ok; then down; listener failed; listener start fails': {'answer': ['atlas-board.service did not come up; nothing after it was started'], 'said': [], 'stdout': '', 'calls': [['ensure_staged_role_tooling', ['CONFIG'], {'print_func': 'SAY', 'runner': 'RUNNER'}], ['board_system_unit_is_active', ['CONFIG'], {'runner': 'RUNNER'}], ['_board_system_unit_action', ['CONFIG', 'start'], {'runner': 'RUNNER'}], ['board_system_unit_is_active', ['CONFIG'], {'runner': 'RUNNER'}], ['_board_system_unit', ['CONFIG'], {}]]},
    'resume:staging ok; board inactive; start fails; then up; listener active; listener start ok': {'answer': ['the board would not start', 'atlas was not resumed past its board; nothing after it was started, and the tenant is still suspended rather than half up'], 'said': [], 'stdout': '', 'calls': [['ensure_staged_role_tooling', ['CONFIG'], {'print_func': 'SAY', 'runner': 'RUNNER'}], ['board_system_unit_is_active', ['CONFIG'], {'runner': 'RUNNER'}], ['_board_system_unit_action', ['CONFIG', 'start'], {'runner': 'RUNNER'}]]},
    'resume:staging ok; board inactive; start fails; then up; listener active; listener start fails': {'answer': ['the board would not start', 'atlas was not resumed past its board; nothing after it was started, and the tenant is still suspended rather than half up'], 'said': [], 'stdout': '', 'calls': [['ensure_staged_role_tooling', ['CONFIG'], {'print_func': 'SAY', 'runner': 'RUNNER'}], ['board_system_unit_is_active', ['CONFIG'], {'runner': 'RUNNER'}], ['_board_system_unit_action', ['CONFIG', 'start'], {'runner': 'RUNNER'}]]},
    'resume:staging ok; board inactive; start fails; then up; listener inactive; listener start ok': {'answer': ['the board would not start', 'atlas was not resumed past its board; nothing after it was started, and the tenant is still suspended rather than half up'], 'said': [], 'stdout': '', 'calls': [['ensure_staged_role_tooling', ['CONFIG'], {'print_func': 'SAY', 'runner': 'RUNNER'}], ['board_system_unit_is_active', ['CONFIG'], {'runner': 'RUNNER'}], ['_board_system_unit_action', ['CONFIG', 'start'], {'runner': 'RUNNER'}]]},
    'resume:staging ok; board inactive; start fails; then up; listener inactive; listener start fails': {'answer': ['the board would not start', 'atlas was not resumed past its board; nothing after it was started, and the tenant is still suspended rather than half up'], 'said': [], 'stdout': '', 'calls': [['ensure_staged_role_tooling', ['CONFIG'], {'print_func': 'SAY', 'runner': 'RUNNER'}], ['board_system_unit_is_active', ['CONFIG'], {'runner': 'RUNNER'}], ['_board_system_unit_action', ['CONFIG', 'start'], {'runner': 'RUNNER'}]]},
    'resume:staging ok; board inactive; start fails; then up; listener failed; listener start ok': {'answer': ['the board would not start', 'atlas was not resumed past its board; nothing after it was started, and the tenant is still suspended rather than half up'], 'said': [], 'stdout': '', 'calls': [['ensure_staged_role_tooling', ['CONFIG'], {'print_func': 'SAY', 'runner': 'RUNNER'}], ['board_system_unit_is_active', ['CONFIG'], {'runner': 'RUNNER'}], ['_board_system_unit_action', ['CONFIG', 'start'], {'runner': 'RUNNER'}]]},
    'resume:staging ok; board inactive; start fails; then up; listener failed; listener start fails': {'answer': ['the board would not start', 'atlas was not resumed past its board; nothing after it was started, and the tenant is still suspended rather than half up'], 'said': [], 'stdout': '', 'calls': [['ensure_staged_role_tooling', ['CONFIG'], {'print_func': 'SAY', 'runner': 'RUNNER'}], ['board_system_unit_is_active', ['CONFIG'], {'runner': 'RUNNER'}], ['_board_system_unit_action', ['CONFIG', 'start'], {'runner': 'RUNNER'}]]},
    'resume:staging ok; board inactive; start fails; then down; listener active; listener start ok': {'answer': ['the board would not start', 'atlas was not resumed past its board; nothing after it was started, and the tenant is still suspended rather than half up'], 'said': [], 'stdout': '', 'calls': [['ensure_staged_role_tooling', ['CONFIG'], {'print_func': 'SAY', 'runner': 'RUNNER'}], ['board_system_unit_is_active', ['CONFIG'], {'runner': 'RUNNER'}], ['_board_system_unit_action', ['CONFIG', 'start'], {'runner': 'RUNNER'}]]},
    'resume:staging ok; board inactive; start fails; then down; listener active; listener start fails': {'answer': ['the board would not start', 'atlas was not resumed past its board; nothing after it was started, and the tenant is still suspended rather than half up'], 'said': [], 'stdout': '', 'calls': [['ensure_staged_role_tooling', ['CONFIG'], {'print_func': 'SAY', 'runner': 'RUNNER'}], ['board_system_unit_is_active', ['CONFIG'], {'runner': 'RUNNER'}], ['_board_system_unit_action', ['CONFIG', 'start'], {'runner': 'RUNNER'}]]},
    'resume:staging ok; board inactive; start fails; then down; listener inactive; listener start ok': {'answer': ['the board would not start', 'atlas was not resumed past its board; nothing after it was started, and the tenant is still suspended rather than half up'], 'said': [], 'stdout': '', 'calls': [['ensure_staged_role_tooling', ['CONFIG'], {'print_func': 'SAY', 'runner': 'RUNNER'}], ['board_system_unit_is_active', ['CONFIG'], {'runner': 'RUNNER'}], ['_board_system_unit_action', ['CONFIG', 'start'], {'runner': 'RUNNER'}]]},
    'resume:staging ok; board inactive; start fails; then down; listener inactive; listener start fails': {'answer': ['the board would not start', 'atlas was not resumed past its board; nothing after it was started, and the tenant is still suspended rather than half up'], 'said': [], 'stdout': '', 'calls': [['ensure_staged_role_tooling', ['CONFIG'], {'print_func': 'SAY', 'runner': 'RUNNER'}], ['board_system_unit_is_active', ['CONFIG'], {'runner': 'RUNNER'}], ['_board_system_unit_action', ['CONFIG', 'start'], {'runner': 'RUNNER'}]]},
    'resume:staging ok; board inactive; start fails; then down; listener failed; listener start ok': {'answer': ['the board would not start', 'atlas was not resumed past its board; nothing after it was started, and the tenant is still suspended rather than half up'], 'said': [], 'stdout': '', 'calls': [['ensure_staged_role_tooling', ['CONFIG'], {'print_func': 'SAY', 'runner': 'RUNNER'}], ['board_system_unit_is_active', ['CONFIG'], {'runner': 'RUNNER'}], ['_board_system_unit_action', ['CONFIG', 'start'], {'runner': 'RUNNER'}]]},
    'resume:staging ok; board inactive; start fails; then down; listener failed; listener start fails': {'answer': ['the board would not start', 'atlas was not resumed past its board; nothing after it was started, and the tenant is still suspended rather than half up'], 'said': [], 'stdout': '', 'calls': [['ensure_staged_role_tooling', ['CONFIG'], {'print_func': 'SAY', 'runner': 'RUNNER'}], ['board_system_unit_is_active', ['CONFIG'], {'runner': 'RUNNER'}], ['_board_system_unit_action', ['CONFIG', 'start'], {'runner': 'RUNNER'}]]},
    'resume:staging fails; board active; start ok; then up; listener active; listener start ok': {'answer': ['the bundle is not staged', 'the helper is stale', 'atlas was not resumed: its panes would start against tooling that is not staged. Nothing was stopped or removed'], 'said': [], 'stdout': '', 'calls': [['ensure_staged_role_tooling', ['CONFIG'], {'print_func': 'SAY', 'runner': 'RUNNER'}]]},
    'resume:staging fails; board active; start ok; then up; listener active; listener start fails': {'answer': ['the bundle is not staged', 'the helper is stale', 'atlas was not resumed: its panes would start against tooling that is not staged. Nothing was stopped or removed'], 'said': [], 'stdout': '', 'calls': [['ensure_staged_role_tooling', ['CONFIG'], {'print_func': 'SAY', 'runner': 'RUNNER'}]]},
    'resume:staging fails; board active; start ok; then up; listener inactive; listener start ok': {'answer': ['the bundle is not staged', 'the helper is stale', 'atlas was not resumed: its panes would start against tooling that is not staged. Nothing was stopped or removed'], 'said': [], 'stdout': '', 'calls': [['ensure_staged_role_tooling', ['CONFIG'], {'print_func': 'SAY', 'runner': 'RUNNER'}]]},
    'resume:staging fails; board active; start ok; then up; listener inactive; listener start fails': {'answer': ['the bundle is not staged', 'the helper is stale', 'atlas was not resumed: its panes would start against tooling that is not staged. Nothing was stopped or removed'], 'said': [], 'stdout': '', 'calls': [['ensure_staged_role_tooling', ['CONFIG'], {'print_func': 'SAY', 'runner': 'RUNNER'}]]},
    'resume:staging fails; board active; start ok; then up; listener failed; listener start ok': {'answer': ['the bundle is not staged', 'the helper is stale', 'atlas was not resumed: its panes would start against tooling that is not staged. Nothing was stopped or removed'], 'said': [], 'stdout': '', 'calls': [['ensure_staged_role_tooling', ['CONFIG'], {'print_func': 'SAY', 'runner': 'RUNNER'}]]},
    'resume:staging fails; board active; start ok; then up; listener failed; listener start fails': {'answer': ['the bundle is not staged', 'the helper is stale', 'atlas was not resumed: its panes would start against tooling that is not staged. Nothing was stopped or removed'], 'said': [], 'stdout': '', 'calls': [['ensure_staged_role_tooling', ['CONFIG'], {'print_func': 'SAY', 'runner': 'RUNNER'}]]},
    'resume:staging fails; board active; start ok; then down; listener active; listener start ok': {'answer': ['the bundle is not staged', 'the helper is stale', 'atlas was not resumed: its panes would start against tooling that is not staged. Nothing was stopped or removed'], 'said': [], 'stdout': '', 'calls': [['ensure_staged_role_tooling', ['CONFIG'], {'print_func': 'SAY', 'runner': 'RUNNER'}]]},
    'resume:staging fails; board active; start ok; then down; listener active; listener start fails': {'answer': ['the bundle is not staged', 'the helper is stale', 'atlas was not resumed: its panes would start against tooling that is not staged. Nothing was stopped or removed'], 'said': [], 'stdout': '', 'calls': [['ensure_staged_role_tooling', ['CONFIG'], {'print_func': 'SAY', 'runner': 'RUNNER'}]]},
    'resume:staging fails; board active; start ok; then down; listener inactive; listener start ok': {'answer': ['the bundle is not staged', 'the helper is stale', 'atlas was not resumed: its panes would start against tooling that is not staged. Nothing was stopped or removed'], 'said': [], 'stdout': '', 'calls': [['ensure_staged_role_tooling', ['CONFIG'], {'print_func': 'SAY', 'runner': 'RUNNER'}]]},
    'resume:staging fails; board active; start ok; then down; listener inactive; listener start fails': {'answer': ['the bundle is not staged', 'the helper is stale', 'atlas was not resumed: its panes would start against tooling that is not staged. Nothing was stopped or removed'], 'said': [], 'stdout': '', 'calls': [['ensure_staged_role_tooling', ['CONFIG'], {'print_func': 'SAY', 'runner': 'RUNNER'}]]},
    'resume:staging fails; board active; start ok; then down; listener failed; listener start ok': {'answer': ['the bundle is not staged', 'the helper is stale', 'atlas was not resumed: its panes would start against tooling that is not staged. Nothing was stopped or removed'], 'said': [], 'stdout': '', 'calls': [['ensure_staged_role_tooling', ['CONFIG'], {'print_func': 'SAY', 'runner': 'RUNNER'}]]},
    'resume:staging fails; board active; start ok; then down; listener failed; listener start fails': {'answer': ['the bundle is not staged', 'the helper is stale', 'atlas was not resumed: its panes would start against tooling that is not staged. Nothing was stopped or removed'], 'said': [], 'stdout': '', 'calls': [['ensure_staged_role_tooling', ['CONFIG'], {'print_func': 'SAY', 'runner': 'RUNNER'}]]},
    'resume:staging fails; board active; start fails; then up; listener active; listener start ok': {'answer': ['the bundle is not staged', 'the helper is stale', 'atlas was not resumed: its panes would start against tooling that is not staged. Nothing was stopped or removed'], 'said': [], 'stdout': '', 'calls': [['ensure_staged_role_tooling', ['CONFIG'], {'print_func': 'SAY', 'runner': 'RUNNER'}]]},
    'resume:staging fails; board active; start fails; then up; listener active; listener start fails': {'answer': ['the bundle is not staged', 'the helper is stale', 'atlas was not resumed: its panes would start against tooling that is not staged. Nothing was stopped or removed'], 'said': [], 'stdout': '', 'calls': [['ensure_staged_role_tooling', ['CONFIG'], {'print_func': 'SAY', 'runner': 'RUNNER'}]]},
    'resume:staging fails; board active; start fails; then up; listener inactive; listener start ok': {'answer': ['the bundle is not staged', 'the helper is stale', 'atlas was not resumed: its panes would start against tooling that is not staged. Nothing was stopped or removed'], 'said': [], 'stdout': '', 'calls': [['ensure_staged_role_tooling', ['CONFIG'], {'print_func': 'SAY', 'runner': 'RUNNER'}]]},
    'resume:staging fails; board active; start fails; then up; listener inactive; listener start fails': {'answer': ['the bundle is not staged', 'the helper is stale', 'atlas was not resumed: its panes would start against tooling that is not staged. Nothing was stopped or removed'], 'said': [], 'stdout': '', 'calls': [['ensure_staged_role_tooling', ['CONFIG'], {'print_func': 'SAY', 'runner': 'RUNNER'}]]},
    'resume:staging fails; board active; start fails; then up; listener failed; listener start ok': {'answer': ['the bundle is not staged', 'the helper is stale', 'atlas was not resumed: its panes would start against tooling that is not staged. Nothing was stopped or removed'], 'said': [], 'stdout': '', 'calls': [['ensure_staged_role_tooling', ['CONFIG'], {'print_func': 'SAY', 'runner': 'RUNNER'}]]},
    'resume:staging fails; board active; start fails; then up; listener failed; listener start fails': {'answer': ['the bundle is not staged', 'the helper is stale', 'atlas was not resumed: its panes would start against tooling that is not staged. Nothing was stopped or removed'], 'said': [], 'stdout': '', 'calls': [['ensure_staged_role_tooling', ['CONFIG'], {'print_func': 'SAY', 'runner': 'RUNNER'}]]},
    'resume:staging fails; board active; start fails; then down; listener active; listener start ok': {'answer': ['the bundle is not staged', 'the helper is stale', 'atlas was not resumed: its panes would start against tooling that is not staged. Nothing was stopped or removed'], 'said': [], 'stdout': '', 'calls': [['ensure_staged_role_tooling', ['CONFIG'], {'print_func': 'SAY', 'runner': 'RUNNER'}]]},
    'resume:staging fails; board active; start fails; then down; listener active; listener start fails': {'answer': ['the bundle is not staged', 'the helper is stale', 'atlas was not resumed: its panes would start against tooling that is not staged. Nothing was stopped or removed'], 'said': [], 'stdout': '', 'calls': [['ensure_staged_role_tooling', ['CONFIG'], {'print_func': 'SAY', 'runner': 'RUNNER'}]]},
    'resume:staging fails; board active; start fails; then down; listener inactive; listener start ok': {'answer': ['the bundle is not staged', 'the helper is stale', 'atlas was not resumed: its panes would start against tooling that is not staged. Nothing was stopped or removed'], 'said': [], 'stdout': '', 'calls': [['ensure_staged_role_tooling', ['CONFIG'], {'print_func': 'SAY', 'runner': 'RUNNER'}]]},
    'resume:staging fails; board active; start fails; then down; listener inactive; listener start fails': {'answer': ['the bundle is not staged', 'the helper is stale', 'atlas was not resumed: its panes would start against tooling that is not staged. Nothing was stopped or removed'], 'said': [], 'stdout': '', 'calls': [['ensure_staged_role_tooling', ['CONFIG'], {'print_func': 'SAY', 'runner': 'RUNNER'}]]},
    'resume:staging fails; board active; start fails; then down; listener failed; listener start ok': {'answer': ['the bundle is not staged', 'the helper is stale', 'atlas was not resumed: its panes would start against tooling that is not staged. Nothing was stopped or removed'], 'said': [], 'stdout': '', 'calls': [['ensure_staged_role_tooling', ['CONFIG'], {'print_func': 'SAY', 'runner': 'RUNNER'}]]},
    'resume:staging fails; board active; start fails; then down; listener failed; listener start fails': {'answer': ['the bundle is not staged', 'the helper is stale', 'atlas was not resumed: its panes would start against tooling that is not staged. Nothing was stopped or removed'], 'said': [], 'stdout': '', 'calls': [['ensure_staged_role_tooling', ['CONFIG'], {'print_func': 'SAY', 'runner': 'RUNNER'}]]},
    'resume:staging fails; board inactive; start ok; then up; listener active; listener start ok': {'answer': ['the bundle is not staged', 'the helper is stale', 'atlas was not resumed: its panes would start against tooling that is not staged. Nothing was stopped or removed'], 'said': [], 'stdout': '', 'calls': [['ensure_staged_role_tooling', ['CONFIG'], {'print_func': 'SAY', 'runner': 'RUNNER'}]]},
    'resume:staging fails; board inactive; start ok; then up; listener active; listener start fails': {'answer': ['the bundle is not staged', 'the helper is stale', 'atlas was not resumed: its panes would start against tooling that is not staged. Nothing was stopped or removed'], 'said': [], 'stdout': '', 'calls': [['ensure_staged_role_tooling', ['CONFIG'], {'print_func': 'SAY', 'runner': 'RUNNER'}]]},
    'resume:staging fails; board inactive; start ok; then up; listener inactive; listener start ok': {'answer': ['the bundle is not staged', 'the helper is stale', 'atlas was not resumed: its panes would start against tooling that is not staged. Nothing was stopped or removed'], 'said': [], 'stdout': '', 'calls': [['ensure_staged_role_tooling', ['CONFIG'], {'print_func': 'SAY', 'runner': 'RUNNER'}]]},
    'resume:staging fails; board inactive; start ok; then up; listener inactive; listener start fails': {'answer': ['the bundle is not staged', 'the helper is stale', 'atlas was not resumed: its panes would start against tooling that is not staged. Nothing was stopped or removed'], 'said': [], 'stdout': '', 'calls': [['ensure_staged_role_tooling', ['CONFIG'], {'print_func': 'SAY', 'runner': 'RUNNER'}]]},
    'resume:staging fails; board inactive; start ok; then up; listener failed; listener start ok': {'answer': ['the bundle is not staged', 'the helper is stale', 'atlas was not resumed: its panes would start against tooling that is not staged. Nothing was stopped or removed'], 'said': [], 'stdout': '', 'calls': [['ensure_staged_role_tooling', ['CONFIG'], {'print_func': 'SAY', 'runner': 'RUNNER'}]]},
    'resume:staging fails; board inactive; start ok; then up; listener failed; listener start fails': {'answer': ['the bundle is not staged', 'the helper is stale', 'atlas was not resumed: its panes would start against tooling that is not staged. Nothing was stopped or removed'], 'said': [], 'stdout': '', 'calls': [['ensure_staged_role_tooling', ['CONFIG'], {'print_func': 'SAY', 'runner': 'RUNNER'}]]},
    'resume:staging fails; board inactive; start ok; then down; listener active; listener start ok': {'answer': ['the bundle is not staged', 'the helper is stale', 'atlas was not resumed: its panes would start against tooling that is not staged. Nothing was stopped or removed'], 'said': [], 'stdout': '', 'calls': [['ensure_staged_role_tooling', ['CONFIG'], {'print_func': 'SAY', 'runner': 'RUNNER'}]]},
    'resume:staging fails; board inactive; start ok; then down; listener active; listener start fails': {'answer': ['the bundle is not staged', 'the helper is stale', 'atlas was not resumed: its panes would start against tooling that is not staged. Nothing was stopped or removed'], 'said': [], 'stdout': '', 'calls': [['ensure_staged_role_tooling', ['CONFIG'], {'print_func': 'SAY', 'runner': 'RUNNER'}]]},
    'resume:staging fails; board inactive; start ok; then down; listener inactive; listener start ok': {'answer': ['the bundle is not staged', 'the helper is stale', 'atlas was not resumed: its panes would start against tooling that is not staged. Nothing was stopped or removed'], 'said': [], 'stdout': '', 'calls': [['ensure_staged_role_tooling', ['CONFIG'], {'print_func': 'SAY', 'runner': 'RUNNER'}]]},
    'resume:staging fails; board inactive; start ok; then down; listener inactive; listener start fails': {'answer': ['the bundle is not staged', 'the helper is stale', 'atlas was not resumed: its panes would start against tooling that is not staged. Nothing was stopped or removed'], 'said': [], 'stdout': '', 'calls': [['ensure_staged_role_tooling', ['CONFIG'], {'print_func': 'SAY', 'runner': 'RUNNER'}]]},
    'resume:staging fails; board inactive; start ok; then down; listener failed; listener start ok': {'answer': ['the bundle is not staged', 'the helper is stale', 'atlas was not resumed: its panes would start against tooling that is not staged. Nothing was stopped or removed'], 'said': [], 'stdout': '', 'calls': [['ensure_staged_role_tooling', ['CONFIG'], {'print_func': 'SAY', 'runner': 'RUNNER'}]]},
    'resume:staging fails; board inactive; start ok; then down; listener failed; listener start fails': {'answer': ['the bundle is not staged', 'the helper is stale', 'atlas was not resumed: its panes would start against tooling that is not staged. Nothing was stopped or removed'], 'said': [], 'stdout': '', 'calls': [['ensure_staged_role_tooling', ['CONFIG'], {'print_func': 'SAY', 'runner': 'RUNNER'}]]},
    'resume:staging fails; board inactive; start fails; then up; listener active; listener start ok': {'answer': ['the bundle is not staged', 'the helper is stale', 'atlas was not resumed: its panes would start against tooling that is not staged. Nothing was stopped or removed'], 'said': [], 'stdout': '', 'calls': [['ensure_staged_role_tooling', ['CONFIG'], {'print_func': 'SAY', 'runner': 'RUNNER'}]]},
    'resume:staging fails; board inactive; start fails; then up; listener active; listener start fails': {'answer': ['the bundle is not staged', 'the helper is stale', 'atlas was not resumed: its panes would start against tooling that is not staged. Nothing was stopped or removed'], 'said': [], 'stdout': '', 'calls': [['ensure_staged_role_tooling', ['CONFIG'], {'print_func': 'SAY', 'runner': 'RUNNER'}]]},
    'resume:staging fails; board inactive; start fails; then up; listener inactive; listener start ok': {'answer': ['the bundle is not staged', 'the helper is stale', 'atlas was not resumed: its panes would start against tooling that is not staged. Nothing was stopped or removed'], 'said': [], 'stdout': '', 'calls': [['ensure_staged_role_tooling', ['CONFIG'], {'print_func': 'SAY', 'runner': 'RUNNER'}]]},
    'resume:staging fails; board inactive; start fails; then up; listener inactive; listener start fails': {'answer': ['the bundle is not staged', 'the helper is stale', 'atlas was not resumed: its panes would start against tooling that is not staged. Nothing was stopped or removed'], 'said': [], 'stdout': '', 'calls': [['ensure_staged_role_tooling', ['CONFIG'], {'print_func': 'SAY', 'runner': 'RUNNER'}]]},
    'resume:staging fails; board inactive; start fails; then up; listener failed; listener start ok': {'answer': ['the bundle is not staged', 'the helper is stale', 'atlas was not resumed: its panes would start against tooling that is not staged. Nothing was stopped or removed'], 'said': [], 'stdout': '', 'calls': [['ensure_staged_role_tooling', ['CONFIG'], {'print_func': 'SAY', 'runner': 'RUNNER'}]]},
    'resume:staging fails; board inactive; start fails; then up; listener failed; listener start fails': {'answer': ['the bundle is not staged', 'the helper is stale', 'atlas was not resumed: its panes would start against tooling that is not staged. Nothing was stopped or removed'], 'said': [], 'stdout': '', 'calls': [['ensure_staged_role_tooling', ['CONFIG'], {'print_func': 'SAY', 'runner': 'RUNNER'}]]},
    'resume:staging fails; board inactive; start fails; then down; listener active; listener start ok': {'answer': ['the bundle is not staged', 'the helper is stale', 'atlas was not resumed: its panes would start against tooling that is not staged. Nothing was stopped or removed'], 'said': [], 'stdout': '', 'calls': [['ensure_staged_role_tooling', ['CONFIG'], {'print_func': 'SAY', 'runner': 'RUNNER'}]]},
    'resume:staging fails; board inactive; start fails; then down; listener active; listener start fails': {'answer': ['the bundle is not staged', 'the helper is stale', 'atlas was not resumed: its panes would start against tooling that is not staged. Nothing was stopped or removed'], 'said': [], 'stdout': '', 'calls': [['ensure_staged_role_tooling', ['CONFIG'], {'print_func': 'SAY', 'runner': 'RUNNER'}]]},
    'resume:staging fails; board inactive; start fails; then down; listener inactive; listener start ok': {'answer': ['the bundle is not staged', 'the helper is stale', 'atlas was not resumed: its panes would start against tooling that is not staged. Nothing was stopped or removed'], 'said': [], 'stdout': '', 'calls': [['ensure_staged_role_tooling', ['CONFIG'], {'print_func': 'SAY', 'runner': 'RUNNER'}]]},
    'resume:staging fails; board inactive; start fails; then down; listener inactive; listener start fails': {'answer': ['the bundle is not staged', 'the helper is stale', 'atlas was not resumed: its panes would start against tooling that is not staged. Nothing was stopped or removed'], 'said': [], 'stdout': '', 'calls': [['ensure_staged_role_tooling', ['CONFIG'], {'print_func': 'SAY', 'runner': 'RUNNER'}]]},
    'resume:staging fails; board inactive; start fails; then down; listener failed; listener start ok': {'answer': ['the bundle is not staged', 'the helper is stale', 'atlas was not resumed: its panes would start against tooling that is not staged. Nothing was stopped or removed'], 'said': [], 'stdout': '', 'calls': [['ensure_staged_role_tooling', ['CONFIG'], {'print_func': 'SAY', 'runner': 'RUNNER'}]]},
    'resume:staging fails; board inactive; start fails; then down; listener failed; listener start fails': {'answer': ['the bundle is not staged', 'the helper is stale', 'atlas was not resumed: its panes would start against tooling that is not staged. Nothing was stopped or removed'], 'said': [], 'stdout': '', 'calls': [['ensure_staged_role_tooling', ['CONFIG'], {'print_func': 'SAY', 'runner': 'RUNNER'}]]},
    'resume:defaults': {'answer': [], 'said': [], 'stdout': 'started board: atlas-board.service\nstarted listener: atlas-listener.service\n', 'calls': [['ensure_staged_role_tooling', ['CONFIG'], {'print_func': 'print', 'runner': 'subprocess.run'}], ['board_system_unit_is_active', ['CONFIG'], {'runner': 'subprocess.run'}], ['_board_system_unit_action', ['CONFIG', 'start'], {'runner': 'subprocess.run'}], ['board_system_unit_is_active', ['CONFIG'], {'runner': 'subprocess.run'}], ['_board_system_unit', ['CONFIG'], {}], ['capture_listener_state', ['CONFIG'], {'config_path': '/nonexistent/syrd405/atlas.json', 'runner': 'subprocess.run'}], ['start_owner_listener', ['CONFIG'], {'config_path': '/nonexistent/syrd405/atlas.json', 'runner': 'subprocess.run'}], ['_listener_user_unit', ['CONFIG'], {}]]},
    'resume:defaults, board already up and listener active': {'answer': [], 'said': [], 'stdout': 'already running board: atlas-board.service\nstarted board: atlas-board.service\nalready running listener: atlas-listener.service\n', 'calls': [['ensure_staged_role_tooling', ['CONFIG'], {'print_func': 'print', 'runner': 'subprocess.run'}], ['board_system_unit_is_active', ['CONFIG'], {'runner': 'subprocess.run'}], ['_board_system_unit', ['CONFIG'], {}], ['board_system_unit_is_active', ['CONFIG'], {'runner': 'subprocess.run'}], ['_board_system_unit', ['CONFIG'], {}], ['capture_listener_state', ['CONFIG'], {'config_path': '/nonexistent/syrd405/atlas.json', 'runner': 'subprocess.run'}], ['_listener_user_unit', ['CONFIG'], {}]]},
}
REACHED: set[str] = set()
#: Where each launcher global the two call is defined; a body that went past the launcher would reach one of these.
HOMES = {board_services: ("_board_system_unit", "_board_system_unit_action", "_listener_user_unit", "board_system_unit_is_active",
                          "capture_listener_state", "start_owner_listener", "stop_owner_listener"),
         presentation_windows: ("close_presentation_window",), residual_processes: ("contain_residual_project_processes",),
         staged_role_tooling: ("ensure_staged_role_tooling",)}

CONFIG = SimpleNamespace(project="atlas")
CONFIG_PATH = Path("/nonexistent/syrd405/atlas.json")
PROC = Path("/nonexistent/syrd405/proc")


def RUNNER(*args: object, **kwargs: object) -> object:
    raise AssertionError("the runner is only passed on")


def SIGNALLER(*args: object, **kwargs: object) -> object:
    raise AssertionError("the signaller is only passed on")


NAMES = {id(RUNNER): "RUNNER", id(SIGNALLER): "SIGNALLER", id(subprocess.run): "subprocess.run", id(os.kill): "os.kill", id(builtins.print): "print"}
BASE = {"_board_system_unit": "atlas-board.service", "_listener_user_unit": "atlas-listener.service"}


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


class contained:
    """The real process spawn and signal refused, and every step's own definition, so only the launcher's stand-ins can answer."""

    def __enter__(self) -> None:
        self.parts = [patched(subprocess, run=refuse("subprocess.run"), Popen=refuse("subprocess.Popen")), patched(os, kill=refuse("os.kill")),
                      *(patched(home, **{name: refuse(f"{home.__name__}.{name}") for name in names}) for home, names in HOMES.items())]
        for part in self.parts:
            part.__enter__()

    def __exit__(self, *exc: object) -> None:
        for part in reversed(self.parts):
            part.__exit__(*exc)


def norm(value: object) -> object:
    if value is CONFIG:
        return "CONFIG"
    if id(value) in NAMES:
        return NAMES[id(value)]
    if isinstance(value, Path):
        return str(value)
    if callable(value):
        return "SAY"
    return value


class Turns(list):
    """Answers handed out one per call, in order."""


def stand_ins(log: list, answers: dict) -> dict:
    def seam(name: str):
        def call(*args: object, **kwargs: object) -> object:
            REACHED.add(name)
            log.append([name, [norm(a) for a in args], {k: norm(v) for k, v in sorted(kwargs.items())}])
            got = answers[name]
            return got.pop(0) if isinstance(got, Turns) else (list(got) if isinstance(got, list) else got)
        return call
    return {name: seam(name) for reads in SEAMS.values() for name in reads}


def run(fn: str, kw: dict, answers: dict, *, defaults: bool) -> object:
    """`defaults`: pass nothing but the config, so the definition-time runner/signaller/print are the ones used (print captured)."""
    log: list = []
    said: list = []
    stdout = io.StringIO()
    if not defaults:
        kw = {**kw, "print_func": lambda line: said.append(line) or log.append(["say"])}
    def waited(config, *, runner):
        # SYRD-670: the resume's own wait on a board it started, recorded like the launcher's seams.
        log.append(["await_started_board", [norm(config)], {"runner": norm(runner)}])
        return answers.get("await_started_board", "")

    def kept(name):
        # SYRD-1000: the stop record, written by a suspension and removed by a resume, recorded like the seams.
        def call(config, *, config_path):
            log.append([name, [norm(config)], {"config_path": norm(config_path)}])
            return answers.get(name, "")
        return call

    with contained(), patched(t, **stand_ins(log, answers)), patched(m, await_started_board=waited), \
            patched(record, mark=kept("mark_suspended"), clear=kept("clear_suspended")), \
            contextlib.redirect_stdout(stdout):
        try:
            got = getattr(m, fn)(CONFIG, config_path=CONFIG_PATH, **({} if defaults else kw))
        except AssertionError:
            raise
        except BaseException as exc:  # noqa: BLE001 -- whatever a mutant raises is an answer to compare
            got = repr(exc)
    return {"answer": got, "said": said, "stdout": stdout.getvalue(), "calls": log}


def cases() -> dict:
    """The cases `gold405.py` measured, built the same way."""
    out = {}
    for window, sessions, residual, listener, board in itertools.product((False, True), repeat=5):
        answers = {**BASE, "close_presentation_window": ["the window would not close"] if window else [], "stop_project": 1 if sessions else 0,
                   "contain_residual_project_processes": ["pid 41 escaped"] if residual else [],
                   "stop_owner_listener": ["the listener would not stop"] if listener else [],
                   "_board_system_unit_action": ["the board would not stop"] if board else []}
        label = ",".join(n for n, f in zip(("window", "sessions", "residual", "listener", "board"), (window, sessions, residual, listener, board)) if f) or "none"
        out[f"suspend:fails {label}"] = ("suspend_tenant", {"gui_user": "syrd405-viewer", "runner": RUNNER, "proc_root": PROC, "signaller": SIGNALLER}, answers, False)
    out["suspend:defaults"] = ("suspend_tenant", {}, {**BASE, "close_presentation_window": [], "stop_project": 0, "contain_residual_project_processes": [],
                                                      "stop_owner_listener": [], "_board_system_unit_action": []}, True)
    out["suspend:defaults, all failing"] = ("suspend_tenant", {}, {**BASE, "close_presentation_window": ["w"], "stop_project": 2,
                                                                   "contain_residual_project_processes": ["r"], "stop_owner_listener": ["l"],
                                                                   "_board_system_unit_action": ["b"]}, True)

    def resume(label, *, staging=(), active=(), start=(), state="inactive", listener=(), defaults=False):
        out[f"resume:{label}"] = ("resume_tenant", {"runner": RUNNER},
                                  {**BASE, "ensure_staged_role_tooling": list(staging), "board_system_unit_is_active": Turns(active),
                                   "_board_system_unit_action": list(start), "capture_listener_state": state, "start_owner_listener": list(listener)}, defaults)
    for staging in ((), ("the bundle is not staged", "the helper is stale")):
        for first in (True, False):
            for start in ((), ("the board would not start",)):
                for second in (True, False):
                    for state in ("active", "inactive", "failed"):
                        for listener in ((), ("the listener would not start",)):
                            label = (f"staging {'fails' if staging else 'ok'}; board {'active' if first else 'inactive'}; start {'fails' if start else 'ok'}; "
                                     f"then {'up' if second else 'down'}; listener {state}; listener start {'fails' if listener else 'ok'}")
                            resume(label, staging=staging, active=(first, second), start=start, state=state, listener=listener)
    resume("defaults", active=(False, True), defaults=True)
    resume("defaults, board already up and listener active", active=(True, True), state="active", defaults=True)
    return out


def test_the_guard_itself_refuses_a_spawn_a_signal_and_each_step_past_the_launcher() -> None:
    attempts = [lambda: subprocess.run(["true"]), lambda: subprocess.Popen(["true"]), lambda: os.kill(os.getpid(), 0),
                *(lambda home=home, name=name: getattr(home, name)(CONFIG) for home, names in HOMES.items() for name in names)]
    for attempt in attempts:
        with contained():
            try:
                attempt()
            except AssertionError as exc:
                refused = " was called: " in str(exc)
            else:
                refused = False
        check(refused, "the guard refuses a spawn, a signal, and each step's own definition")


# --- structure -----------------------------------------------------------------------------------------------------


def test_the_module_loads_nothing_of_switchyards_at_import() -> None:
    result = python("import sys, scripts.tenant_suspension as m; "
                    "print(sorted(n for n in sys.modules if n.startswith('scripts.') and n != m.__name__))")
    check(result.returncode == 0 and result.stdout.strip() == "[]",
          f"it imports on its own and loads nothing else of Switchyard's: {result.stdout}{result.stderr[-400:]}")


def test_either_import_order_gives_one_set_of_objects_and_the_defaults() -> None:
    for order in (("scripts.tenant_suspension", "scripts.team_launcher"), ("scripts.team_launcher", "scripts.tenant_suspension")):
        result = python("import importlib, inspect, os, subprocess; "
                        f"[importlib.import_module(n) for n in {order!r}]; "
                        "import scripts.team_launcher as t, scripts.tenant_suspension as m; "
                        "s = inspect.signature(m.suspend_tenant).parameters; r = inspect.signature(m.resume_tenant).parameters; "
                        f"print(all(getattr(t, n) is getattr(m, n) for n in {MOVED!r}), "
                        "s['runner'].default is subprocess.run and s['signaller'].default is os.kill and s['print_func'].default is print "
                        "and s['gui_user'].default == '' and s['proc_root'].default is None "
                        "and r['runner'].default is subprocess.run and r['print_func'].default is print "
                        "and list(s) == ['config', 'config_path', 'gui_user', 'runner', 'proc_root', 'signaller', 'print_func'] "
                        "and list(r) == ['config', 'config_path', 'runner', 'print_func'], "
                        "not hasattr(m, 'ProjectConfig') and not hasattr(m, 'launcher') and not hasattr(m, 'stop_project'))")
        check(result.stdout.strip() == "True True True", f"{' then '.join(order)}: {result.stdout}{result.stderr[-600:]}")
    check(m.os is os and m.subprocess is subprocess and m.Path is Path, "the standard-library names are the module's own")


#: Imports a moved function gained after the move, after the launcher's: SYRD-912's placement note, a leaf.
# SYRD-1000: each also keeps the record that the tenant was stopped on purpose, from its own module.
LATER_IMPORTS = {"suspend_tenant": ["from scripts import tenant_suspension_record"],
                 "resume_tenant": ["from scripts import tenant_placement, tenant_suspension_record"]}


def test_the_seams_read_through_the_launcher_and_nothing_bound() -> None:
    tree = ast.parse((ROOT / "scripts" / "tenant_suspension.py").read_text(encoding="utf-8"))
    for name in MOVED:
        node = next(n for n in tree.body if getattr(n, "name", None) == name)
        through: dict[str, int] = {}
        for x in ast.walk(node):
            if isinstance(x, ast.Attribute) and isinstance(x.value, ast.Name) and x.value.id == "launcher":
                through[x.attr] = through.get(x.attr, 0) + 1
        expected = SEAMS[name]
        check(through == expected, f"{name}: each launcher name read through it exactly as often as before: {through}")
        imports = [ast.unparse(x) for x in ast.walk(node) if isinstance(x, (ast.Import, ast.ImportFrom))]
        first = 1 if ast.get_docstring(node) is not None else 0
        check(imports == ["from scripts import team_launcher as launcher", *LATER_IMPORTS.get(name, [])]
              and ast.unparse(node.body[first]) == imports[0],
              f"{name}: the launcher imported once, first thing when it runs: {imports}")
        skip = {id(y) for part in [node.returns, *(a.annotation for a in node.args.args + node.args.kwonlyargs), *node.args.defaults,
                                   *[d for d in node.args.kw_defaults if d],
                                   *(x.annotation for x in ast.walk(node) if isinstance(x, ast.AnnAssign))] if part is not None for y in ast.walk(part)}
        bare = sorted({x.id for x in ast.walk(node) if isinstance(x, ast.Name) and isinstance(x.ctx, ast.Load) and x.id in expected and id(x) not in skip})
        check(bare == [], f"{name}: none of them read past it: {bare}")
        defaults = [ast.unparse(d) for d in node.args.kw_defaults if d is not None]
        check([d for d in defaults if d in ("subprocess.run", "os.kill", "print")] == (["subprocess.run", "os.kill", "print"] if name == "suspend_tenant"
                                                                                       else ["subprocess.run", "print"]),
              f"{name}: the runner, signaller and print defaults are bound when it is defined: {defaults}")
    top = [ast.unparse(n) for n in tree.body if isinstance(n, (ast.Import, ast.ImportFrom))]
    tc = [ast.unparse(n) for n in tree.body if isinstance(n, ast.If)]
    # SYRD-670: `time`, for the resume's bounded wait on the board it started.
    check(top == ["from __future__ import annotations", "import os", "import subprocess", "import time", "from pathlib import Path",
                  "from typing import TYPE_CHECKING, Any, Callable"] and tc == ["if TYPE_CHECKING:\n    from scripts.team_launcher import ProjectConfig"],
          f"only the standard library at the top, and the annotation's type under TYPE_CHECKING: {top} {tc}")
    order = [n.name for n in tree.body if isinstance(n, (ast.FunctionDef, ast.ClassDef, ast.Assign))]
    # SYRD-670 adds the resume's own bounded wait on the board it started, defined just before it; it reads the unit's
    # name and state through the launcher, as the resume does, and nothing else of the launcher's.
    check(order == ["suspend_tenant", "await_started_board", "resume_tenant"],
          f"the two in the launcher's order, the resume's wait before it, and nothing else: {order}")
    waiting = next(n for n in tree.body if isinstance(n, ast.FunctionDef) and n.name == "await_started_board")
    reads: dict[str, int] = {}
    for x in ast.walk(waiting):
        if isinstance(x, ast.Attribute) and isinstance(x.value, ast.Name) and x.value.id == "launcher":
            reads[x.attr] = reads.get(x.attr, 0) + 1
    check(reads == {"_board_system_unit": 1, "board_system_unit_is_active": 1},
          f"the wait's call-time reads of the launcher: {reads}")


def test_the_launcher_reexports_the_two_and_dispatches_through_them() -> None:
    tree = ast.parse((ROOT / "scripts" / "team_launcher.py").read_text(encoding="utf-8"))
    imports = [n for n in tree.body if isinstance(n, ast.ImportFrom) and n.module == "scripts.tenant_suspension"]
    check(len(imports) == 1 and sorted(a.name for a in imports[0].names) == sorted(MOVED) and all(a.asname is None for a in imports[0].names),
          "one explicit import of exactly the two, unaliased")
    check(imports[0].lineno < min(n.lineno for n in tree.body if isinstance(n, (ast.FunctionDef, ast.ClassDef))),
          "at the top, above every definition that could read them")
    defined = {getattr(n, "name", None) for n in tree.body} | {x.id for n in tree.body if isinstance(n, ast.Assign) for x in n.targets if isinstance(x, ast.Name)}
    # A neighbour stays reachable on the launcher: defined there, or -- once a later slice moves it on -- re-exported there, unaliased.
    exported = {a.name for n in tree.body if isinstance(n, ast.ImportFrom) and (n.module or "").startswith("scripts.")
                for a in n.names if a.asname is None}
    check(not defined & set(MOVED) and {"_plan_data_from_config", "stop_project", "switchyard_main"} <= defined | exported,
          "the launcher defines neither, and keeps its neighbours and its dispatcher, its own or re-exported")
    calls: dict = {}
    for fn in launcher_body(ROOT, tree):
        if isinstance(fn, ast.FunctionDef):
            for x in ast.walk(fn):
                if isinstance(x, ast.Call) and ast.unparse(x.func).split(".")[-1] in MOVED:
                    calls.setdefault(fn.name, {}).setdefault(ast.unparse(x.func), 0)
                    calls[fn.name][ast.unparse(x.func)] += 1
    check(calls == DISPATCH, f"the dispatcher calls both by its own globals, as often as before: {calls}")


# --- behaviour -----------------------------------------------------------------------------------------------------


def with_the_wait(golden: dict) -> dict:
    """The baseline's calls with SYRD-670's one addition: where the resume started the board itself and went on to
    say so -- `start`, a look that found it active, then naming the unit -- it waits for the board to answer, there."""
    calls = list(golden["calls"])
    told = " ".join(golden["said"]) + golden["stdout"]
    if "started board:" not in told or "already running board" in told:
        return golden  # the board was not started here, or it never came up: the resume never reached the wait
    for i, call in enumerate(calls[:-2]):
        if call[:2] == ["_board_system_unit_action", ["CONFIG", "start"]] and calls[i + 1][0] == "board_system_unit_is_active" \
                and calls[i + 2][0] == "_board_system_unit":
            calls.insert(i + 2, ["await_started_board", ["CONFIG"], {"runner": calls[i + 1][2]["runner"]}])
            break
    return {**golden, "calls": calls}


def with_the_record(golden: dict, fn: str) -> dict:
    """SYRD-1000's one addition: a suspension records the stop before anything else; a resume removes it first."""
    name = "mark_suspended" if fn == "suspend_tenant" else "clear_suspended"
    return {**golden, "calls": [[name, ["CONFIG"], {"config_path": norm(CONFIG_PATH)}], *golden["calls"]]}


def test_a_stop_not_recorded_is_said_and_the_rest_still_done() -> None:
    fn, kw, answers, defaults = cases()["suspend:fails none"]
    got = run(fn, kw, {**answers, "mark_suspended": "atlas's stop was not recorded"}, defaults=defaults)
    check(got["answer"] == [] and got["said"][0] == "switchyard: atlas's stop was not recorded"
          and got["said"][1:] == GOLDEN["suspend:fails none"]["said"]
          and [c[0] for c in got["calls"] if c[0] != "say"][1:] == [c[0] for c in GOLDEN["suspend:fails none"]["calls"]
                                                                  if c[0] != "say"],
          f"a suspension whose record failed says so, is not a problem of the stop, and still stops everything: {got}")
    fn, kw, answers, defaults = cases()["resume:staging ok; board active; start ok; then up; listener active; listener start ok"]
    got = run(fn, kw, {**answers, "clear_suspended": "atlas's stop record is still there"}, defaults=defaults)
    want = with_the_wait(GOLDEN["resume:staging ok; board active; start ok; then up; listener active; listener start ok"])
    check(got["answer"] == want["answer"] and got["said"][0] == "switchyard: atlas's stop record is still there"
          and got["said"][1:] == want["said"],
          f"a record a resume could not remove is said, and the resume goes on: {got}")


def test_every_suspension_and_resume_is_the_baselines() -> None:
    measured = cases()
    check(sorted(measured) == sorted(GOLDEN), "every measured case is asserted, and nothing else")
    waits = sorted(label for label in GOLDEN if with_the_wait(GOLDEN[label]) != GOLDEN[label])
    check(waits == sorted(["resume:defaults"] + [f"resume:staging ok; board inactive; start ok; then up; listener {state}; "
                                                f"listener start {outcome}" for state in ("active", "inactive", "failed")
                                                for outcome in ("ok", "fails")]),
          f"the wait is added exactly where the resume started the board and saw it up, and nowhere else: {waits}")
    for label, (fn, kw, answers, defaults) in measured.items():
        got = run(fn, kw, answers, defaults=defaults)
        check(got == with_the_record(with_the_wait(GOLDEN[label]), fn),
              f"{label}: the baseline's answer, messages and every call in order, the wait and the record added: {got}")


def test_a_board_that_never_answers_stops_the_resume_there() -> None:
    """SYRD-670: what the wait says is the resume's answer; nothing after it -- no "started", no listener -- runs."""
    fn, kw, answers, defaults = cases()["resume:staging ok; board inactive; start ok; then up; listener inactive; listener start ok"]
    got = run(fn, kw, {**answers, "await_started_board": "atlas-board.service started, but atlas's board never answered"},
              defaults=defaults)
    check(got["answer"] == ["atlas-board.service started, but atlas's board never answered"] and got["said"] == []
          and [c[0] for c in got["calls"]] == ["clear_suspended", "ensure_staged_role_tooling", "board_system_unit_is_active",
                                               "_board_system_unit_action", "board_system_unit_is_active", "await_started_board"],
          f"the wait's problem is the answer, and the resume stops at it: {got}")


def test_a_suspension_attempts_every_step_and_a_resume_stops_at_its_boundary() -> None:
    every = [c[0] for c in GOLDEN["suspend:fails window,sessions,residual,listener,board"]["calls"]]
    check(every == ["close_presentation_window", "stop_project", "contain_residual_project_processes", "stop_owner_listener", "_board_system_unit_action"],
          f"with every step failing, a suspension still attempts every one, in order: {every}")
    staged = [c[0] for c in GOLDEN["resume:staging fails; board inactive; start ok; then up; listener inactive; listener start ok"]["calls"]]
    check(staged == ["ensure_staged_role_tooling"], f"unstaged tooling: nothing after it is asked or started: {staged}")
    down = [c[0] for c in GOLDEN["resume:staging ok; board inactive; start ok; then down; listener inactive; listener start ok"]["calls"]]
    check("capture_listener_state" not in down and "start_owner_listener" not in down, f"a board that did not come up: no listener: {down}")


def test_every_launcher_seam_is_reached() -> None:
    expected = {name for reads in SEAMS.values() for name in reads}
    check(REACHED == expected, f"a stand-in on the launcher reached every seam: missing {sorted(expected - REACHED)}, extra {sorted(REACHED - expected)}")


STRUCTURE = ("test_the_module_loads_nothing_of_switchyards_at_import", "test_either_import_order_gives_one_set_of_objects_and_the_defaults",
             "test_the_seams_read_through_the_launcher_and_nothing_bound", "test_the_launcher_reexports_the_two_and_dispatches_through_them")
LAST = ("test_every_launcher_seam_is_reached",)


def main() -> int:
    names = sorted(name for name, value in globals().items() if name.startswith("test_") and callable(value))
    for name in [*STRUCTURE, *(name for name in names if name not in STRUCTURE + LAST), *LAST]:
        globals()[name]()
    print(f"tenant_suspension_boundary_test: {CHECKS} checks ok")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
