"""CLI entrypoint for the ticket-board browser tool."""

from __future__ import annotations

import argparse
import os
import signal
import shlex
import sys
import threading
import webbrowser
from pathlib import Path

from .app import (
    ASSET_DIR_DEFAULT,
    FRAME_DIR_DEFAULT,
    POSTGRES_DSN_DEFAULT,
    TicketBoardApp,
)
from . import privileged_jobs
from .commit_repos import commit_git_dir_env_for_project
from .server import (
    DirectorNotifier,
    LocalRoleAuthority,
    ProcessRoleAuthority,
    TicketBoardEventHub,
    TicketBoardServer,
    TicketBoardUnixServer,
)

DEFAULT_UNIX_SOCKET = (
    os.environ.get("TICKET_BOARD_SOCKET", "").strip()
    or os.environ.get("PGU_TICKET_BOARD_SOCKET", "").strip()
    or "/run/pgu-ticket-board/ticket-board.sock"
)


def _report_credentials(path: str) -> tuple[str, str]:
    """Read the two report secrets as data, never as process environment.

    The file is normally a systemd credential copied from the tenant's legacy
    board env file.  Only these two assignments have meaning here; an injected
    ``PYTHONPATH``, ``LD_PRELOAD`` or database setting is inert text.
    """
    if not path:
        return "", ""
    try:
        lines = Path(path).read_text(encoding="utf-8").splitlines()
    except OSError as exc:
        raise SystemExit(f"ticket-board: cannot read report credentials {path}: {exc}") from None
    found: dict[str, str] = {}
    allowed = {"TICKET_BOARD_TENANT_REPORT_TOKEN", "TICKET_BOARD_REPORT_BINDING_KEY"}
    for raw in lines:
        stripped = raw.strip()
        if not stripped or stripped.startswith("#"):
            continue
        key, separator, value = stripped.partition("=")
        if not separator or key not in allowed:
            continue
        try:
            words = shlex.split(value, comments=False, posix=True)
        except ValueError as exc:
            raise SystemExit(f"ticket-board: malformed {key} in report credentials: {exc}") from None
        if len(words) != 1:
            raise SystemExit(f"ticket-board: malformed {key} in report credentials")
        found[key] = words[0]
    return (found.get("TICKET_BOARD_TENANT_REPORT_TOKEN", ""),
            found.get("TICKET_BOARD_REPORT_BINDING_KEY", ""))


def parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(description='Serve a lightweight local "Jira but easier" ticket board.')
    parser.add_argument(
        "--database",
        default=POSTGRES_DSN_DEFAULT,
        help="Postgres connection string. Default: TICKET_BOARD_DATABASE_URL or DATABASE_URL.",
    )
    parser.add_argument("--frames", default=str(FRAME_DIR_DEFAULT), help=f"Screenshot directory. Default: {FRAME_DIR_DEFAULT}")
    parser.add_argument("--assets", default=str(ASSET_DIR_DEFAULT), help=f"Uploaded attachment directory. Default: {ASSET_DIR_DEFAULT}")
    parser.add_argument(
        "--commit-git-dir",
        default="",
        help=f"Git repository path or {os.pathsep}-separated paths used to verify ticket commit hashes. Default: {commit_git_dir_env_for_project()}.",
    )
    parser.add_argument("--host", default="127.0.0.1", help="Bind host. Default: 127.0.0.1")
    parser.add_argument("--port", type=int, default=8770, help="Bind port. Default: 8770")
    parser.add_argument(
        "--unix-socket",
        default=DEFAULT_UNIX_SOCKET,
        help=f"Unix-domain socket path for local pane writes with SO_PEERCRED caller identity. Default: {DEFAULT_UNIX_SOCKET}.",
    )
    parser.add_argument(
        "--tenant-report-token",
        default=os.environ.get("TICKET_BOARD_TENANT_REPORT_TOKEN", "").strip(),
        help="Enable tenant upstream report filing with this shared HTTP token. Default: TICKET_BOARD_TENANT_REPORT_TOKEN.",
    )
    parser.add_argument(
        "--tenant-report-binding-key",
        default=os.environ.get("TICKET_BOARD_REPORT_BINDING_KEY", "").strip(),
        help="The board's own key for tenant report credentials bound to a project (SYRD-677); never given to a "
             "tenant. Default: TICKET_BOARD_REPORT_BINDING_KEY.",
    )
    parser.add_argument(
        "--report-credentials-file",
        default="",
        help="Read only the report token and binding key from this data file; no assignment becomes environment.",
    )
    parser.add_argument("--open-browser", action="store_true", help="Open the board URL automatically.")
    parser.add_argument(
        "--board-ui-record",
        default="",
        help="The project's root-owned record of approved board UI users (SYRD-598). On the command line, never "
             "from the environment: the tenant's EnvironmentFile can override that. Without it the board UI lends "
             "no Director operation.",
    )
    return parser.parse_args()


def run_server(args: argparse.Namespace) -> int:
    credential_token, credential_binding = _report_credentials(
        str(getattr(args, "report_credentials_file", "") or "")
    )
    if credential_token:
        args.tenant_report_token = credential_token
    if credential_binding:
        args.tenant_report_binding_key = credential_binding
    commit_git_dir_arg = str(getattr(args, "commit_git_dir", "") or "")
    if getattr(args, "board_ui_record", ""):
        from . import ui_user_identity

        ui_user_identity.RECORD_PATH = Path(args.board_ui_record)
    app = TicketBoardApp(
        frame_dir=Path(args.frames),
        asset_dir=Path(args.assets),
        commit_git_dir=commit_git_dir_arg if commit_git_dir_arg else None,
        database_url=args.database,
    )
    # SYRD-1185: fail a real board start before listening if the page cannot be built.
    from .frontend import render_html

    render_html(
        project=getattr(app, "project", "pgu"),
        project_name=getattr(app, "project_name", "PGU"),
        ticket_prefix=getattr(app, "ticket_prefix", "PGU"),
    )
    event_hub = TicketBoardEventHub(app)
    director_notifier = DirectorNotifier()
    role_authority = None
    if args.unix_socket:
        if os.environ.get("TICKET_BOARD_PROCESS_AUTHORITY", "").strip() == "1":
            role_authority = ProcessRoleAuthority(
                app, os.environ.get("TICKET_BOARD_TENANT_USER", "")
            )
        else:
            role_authority = LocalRoleAuthority.from_environ()
    server = TicketBoardServer(
        (args.host, args.port),
        app,
        events=event_hub,
        director_notifier=director_notifier,
        report_token=getattr(args, "tenant_report_token", ""),
        report_binding_key=getattr(args, "tenant_report_binding_key", ""),
    )
    unix_server = None
    unix_thread = None
    if args.unix_socket:
        try:
            unix_server = TicketBoardUnixServer(
                Path(args.unix_socket),
                app,
                events=event_hub,
                director_notifier=director_notifier,
                role_authority=role_authority,
                report_token=getattr(args, "tenant_report_token", ""),
                report_binding_key=getattr(args, "tenant_report_binding_key", ""),
            )
        except OSError as exc:
            print(f"[ticket-board] WARNING: local write socket disabled at {args.unix_socket}: {exc}", file=sys.stderr)
        else:
            unix_thread = threading.Thread(target=unix_server.serve_forever, name="ticket-board-unix-socket", daemon=True)
            unix_thread.start()
    # SYRD-113: root's privileged jobs, recorded on their tickets by this
    # service -- never by the listener, whose account every role shares.
    privileged_jobs.start_reconciler(app)
    host, port = server.server_address[:2]
    url = f"http://{host}:{port}/"
    print(f"[ticket-board] backend: {app.store_backend}")
    print(f"[ticket-board] frames: {app.frame_dir}")
    print(f"[ticket-board] assets: {app.asset_dir}")
    print(f"[ticket-board] listening on {url}")
    if unix_server is not None:
        print(f"[ticket-board] local write socket: {args.unix_socket}")
    print(f"[ticket-board] tenant report endpoint: {'enabled' if getattr(args, 'tenant_report_token', '') else 'disabled'}")
    print("[ticket-board] press Ctrl+C to stop")
    if args.open_browser:
        threading.Timer(0.25, lambda: webbrowser.open(url)).start()
    shutdown_started = threading.Event()
    shutdown_complete = threading.Event()

    def request_shutdown(signum: int, _frame: object) -> None:
        if shutdown_started.is_set():
            return
        shutdown_started.set()
        signal_name = signal.Signals(signum).name
        print(f"\n[ticket-board] received {signal_name}; stopping")

        def shutdown_servers() -> None:
            try:
                if unix_server is not None:
                    unix_server.shutdown()
                server.shutdown()
            finally:
                shutdown_complete.set()

        threading.Thread(target=shutdown_servers, name="ticket-board-shutdown", daemon=True).start()

    previous_sigterm = signal.getsignal(signal.SIGTERM)
    previous_sigint = signal.getsignal(signal.SIGINT)
    signal.signal(signal.SIGTERM, request_shutdown)
    signal.signal(signal.SIGINT, request_shutdown)
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        print("\n[ticket-board] stopping")
    finally:
        signal.signal(signal.SIGTERM, previous_sigterm)
        signal.signal(signal.SIGINT, previous_sigint)
        if shutdown_started.is_set():
            shutdown_complete.wait(timeout=5)
        elif unix_server is not None:
            unix_server.shutdown()
        if unix_server is not None:
            unix_server.server_close()
        if unix_thread is not None:
            unix_thread.join(timeout=2)
        server.server_close()
        event_hub.close()
        director_notifier.close()
    return 0


def main() -> int:
    return run_server(parse_args())
