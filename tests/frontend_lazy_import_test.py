#!/usr/bin/env python3
"""SYRD-1185: board page modules load lazily on first page request, while release smoke and real start still fail closed."""

from __future__ import annotations

import shutil
import subprocess
import sys
import tempfile
import threading
import unittest
import urllib.request
from pathlib import Path
from unittest.mock import MagicMock, patch

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))


class FrontendLazyImportTests(unittest.TestCase):
    def test_server_and_cli_import_do_not_load_frontend_modules(self) -> None:
        code = """
import sys
from unittest.mock import MagicMock
import scripts.ticket_board.cli
from scripts.ticket_board.server import TicketBoardServer

loaded = [name for name in sys.modules if name == "scripts.ticket_board.frontend" or name.startswith("scripts.ticket_board.frontend_")]
assert not loaded, f"frontend modules loaded on import: {loaded}"

app = MagicMock()
app.project = "syrd"
app.project_name = "SYRD"
app.ticket_prefix = "SYRD"
srv = TicketBoardServer(("127.0.0.1", 0), app, events=MagicMock(), director_notifier=MagicMock())
try:
    loaded_after_init = [name for name in sys.modules if name == "scripts.ticket_board.frontend" or name.startswith("scripts.ticket_board.frontend_")]
    assert not loaded_after_init, f"frontend modules loaded on server init: {loaded_after_init}"
finally:
    srv.server_close()
"""
        proc = subprocess.run([sys.executable, "-B", "-c", code], cwd=ROOT, capture_output=True, text=True, check=False)
        self.assertEqual(proc.returncode, 0, msg=proc.stdout + proc.stderr)

    def test_first_page_request_loads_frontend_and_serves_page(self) -> None:
        code = """
import sys, threading, urllib.request
from unittest.mock import MagicMock
from scripts.ticket_board.server import TicketBoardServer

assert "scripts.ticket_board.frontend" not in sys.modules
app = MagicMock()
app.project = "syrd"
app.project_name = "SYRD"
app.ticket_prefix = "SYRD"
srv = TicketBoardServer(("127.0.0.1", 0), app, events=MagicMock(), director_notifier=MagicMock())
port = srv.server_address[1]
t = threading.Thread(target=srv.serve_forever, daemon=True)
t.start()
try:
    with urllib.request.urlopen(f"http://127.0.0.1:{port}/") as resp:
        body = resp.read().decode("utf-8")
    assert "scripts.ticket_board.frontend" in sys.modules
    assert "SYRD Ticket Board" in body
    assert "BOARD_IDENTITY" in body
finally:
    srv.shutdown()
    srv.server_close()
"""
        proc = subprocess.run([sys.executable, "-B", "-c", code], cwd=ROOT, capture_output=True, text=True, check=False)
        self.assertEqual(proc.returncode, 0, msg=proc.stdout + proc.stderr)

    def test_release_smoke_still_discovers_and_rejects_broken_page_module(self) -> None:
        from scripts import release_smoke

        modules = release_smoke.served_modules(ROOT / "scripts")
        self.assertIn("frontend", modules)
        self.assertIn("frontend_script_app", modules)

        with tempfile.TemporaryDirectory() as tmp:
            release = Path(tmp) / "release"
            shutil.copytree(ROOT / "scripts", release / "scripts", ignore=shutil.ignore_patterns("__pycache__", "*.pyc"))
            shutil.copytree(ROOT / "examples", release / "examples")
            broken = release / "scripts" / "ticket_board" / "frontend_script_app.py"
            broken.write_text("def broken(:\n", encoding="utf-8")
            proc = subprocess.run(
                [sys.executable, "-I", "-B", str(ROOT / "scripts" / "release_smoke.py"),
                 "--release", str(release), "--project", "syrd"],
                cwd=ROOT,
                capture_output=True,
                text=True,
                check=False,
            )
            self.assertNotEqual(proc.returncode, 0, msg="release_smoke must refuse a syntax error in a page module")
            combined = proc.stdout + proc.stderr
            self.assertTrue("NOT READY" in combined or "SyntaxError" in combined, msg=combined)

    def test_cli_run_server_builds_page_before_binding(self) -> None:
        from scripts.ticket_board import cli

        args = MagicMock(
            report_credentials_file="",
            commit_git_dir="",
            board_ui_record="",
            frames="/tmp",
            assets="/tmp",
            database="postgresql://unused",
            host="127.0.0.1",
            port=0,
            unix_socket="",
            tenant_report_token="",
            tenant_report_binding_key="",
            open_browser=False,
        )
        fake_app = MagicMock(project="syrd", project_name="SYRD", ticket_prefix="SYRD")
        with (
            patch.object(cli, "TicketBoardApp", return_value=fake_app),
            patch.object(cli, "TicketBoardServer") as mock_server,
            patch("scripts.ticket_board.frontend.render_html", side_effect=RuntimeError("broken page")),
        ):
            with self.assertRaisesRegex(RuntimeError, "broken page"):
                cli.run_server(args)
            mock_server.assert_not_called()


if __name__ == "__main__":
    unittest.main()
