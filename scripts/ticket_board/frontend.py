"""Tenant-aware frontend for the ticket-board browser UI."""

from __future__ import annotations

import html
import json

from .frontend_markup import MARKUP
from .frontend_script_app import SCRIPT_APP
from .frontend_script_board_menu import MARKUP_BOARD_MENU, SCRIPT_BOARD_MENU, STYLE_BOARD_MENU
from .frontend_script_complexity import MARKUP_COMPLEXITY, SCRIPT_COMPLEXITY, STYLE_COMPLEXITY
from .frontend_script_core import SCRIPT_CORE
from .frontend_script_delegation import SCRIPT_DELEGATION
from .frontend_script_detail import SCRIPT_DETAIL
from .frontend_script_director_capacity import SCRIPT_DIRECTOR_CAPACITY
from .frontend_script_markdown import SCRIPT_MARKDOWN, STYLE_MARKDOWN
from .frontend_script_plan import MARKUP_PLAN_CONTROLS, MARKUP_PLAN_OVERLAY, SCRIPT_PLAN, STYLE_PLAN
from .frontend_script_project_completion import MARKUP_PROJECT_BADGE, SCRIPT_PROJECT_COMPLETION, STYLE_PROJECT_COMPLETION
from .frontend_script_provider_fallback import (MARKUP_PROVIDER_FALLBACK, SCRIPT_PROVIDER_FALLBACK,
                                                STYLE_PROVIDER_FALLBACK)
from .frontend_script_reports import SCRIPT_REPORTS
from .frontend_script_stage_strip import SCRIPT_STAGE_STRIP, STYLE_STAGE_STRIP
from .frontend_script_uat import SCRIPT_UAT, STYLE_UAT
from .frontend_script_autonomous_mode import (MARKUP_AUTONOMOUS_MODE, SCRIPT_AUTONOMOUS_MODE,
                                                STYLE_AUTONOMOUS_MODE)
from .frontend_script_work_pause import MARKUP_WORK_PAUSE, SCRIPT_WORK_PAUSE, STYLE_WORK_PAUSE
from .frontend_style import STYLE


def _inline_json(value: object) -> str:
    return (
        json.dumps(value, ensure_ascii=False, separators=(",", ":"))
        .replace("&", "\\u0026")
        .replace("<", "\\u003c")
        .replace(">", "\\u003e")
        .replace("\u2028", "\\u2028")
        .replace("\u2029", "\\u2029")
    )


def render_html(*, project: str = "pgu", project_name: str = "PGU", ticket_prefix: str = "PGU") -> str:
    normalized_project = str(project or "pgu").strip().lower() or "pgu"
    normalized_name = str(project_name or normalized_project).strip() or normalized_project
    normalized_prefix = str(ticket_prefix or normalized_project).strip().upper() or "PGU"
    board_title = f"{normalized_name} Ticket Board"
    markup = MARKUP.replace("__TICKET_BOARD_HEADING__</h1>", "__TICKET_BOARD_HEADING__</h1>" + MARKUP_PROJECT_BADGE, 1)  # SYRD-924
    markup = markup.replace("__TICKET_BOARD_HEADING__", html.escape(board_title), 1)
    markup = markup.replace('        <div id="directorCapacityAlert"', MARKUP_WORK_PAUSE + MARKUP_AUTONOMOUS_MODE + MARKUP_PROVIDER_FALLBACK + MARKUP_COMPLEXITY + '        <div id="directorCapacityAlert"', 1)  # SYRD-756, SYRD-1025, SYRD-1036, SYRD-1038
    header_end = '      </div>\n      <div id="boardScroll"'
    markup = markup.replace(header_end, MARKUP_BOARD_MENU + header_end, 1)  # the header's top right corner (SYRD-1178)
    markup = markup.replace('            <div id="stageNav"', MARKUP_PLAN_CONTROLS + '            <div id="stageNav"', 1)  # SYRD-850
    markup = markup.replace('  <div id="imageLightboxOverlay"', MARKUP_PLAN_OVERLAY + '\n  <div id="imageLightboxOverlay"', 1)
    identity_script = _inline_json(
        {"project": normalized_project, "projectName": normalized_name, "ticketPrefix": normalized_prefix}
    )
    return (
        "<!doctype html>\n"
        "<html lang=\"en\">\n"
        "<head>\n"
        "  <meta charset=\"utf-8\">\n"
        f"  <title>{html.escape(board_title)}</title>\n"
        "  <meta name=\"viewport\" content=\"width=device-width, initial-scale=1\">\n"
        "  <style>\n"
        + STYLE
        + STYLE_UAT
        + STYLE_MARKDOWN
        + STYLE_STAGE_STRIP
        + STYLE_WORK_PAUSE
        + STYLE_AUTONOMOUS_MODE
        + STYLE_PROVIDER_FALLBACK
        + STYLE_COMPLEXITY
        + STYLE_BOARD_MENU
        + STYLE_PROJECT_COMPLETION
        + STYLE_PLAN
        + "  </style>\n"
        + "</head>\n"
        + "<body>\n"
        + markup
        + "  <script>\n"
        + f"    const BOARD_IDENTITY = Object.freeze({identity_script});\n"
        + SCRIPT_CORE
        + SCRIPT_MARKDOWN
        + SCRIPT_DETAIL
        + SCRIPT_DELEGATION
        + SCRIPT_UAT
        + SCRIPT_APP
        + SCRIPT_REPORTS
        + SCRIPT_DIRECTOR_CAPACITY
        + SCRIPT_WORK_PAUSE
        + SCRIPT_AUTONOMOUS_MODE
        + SCRIPT_PROVIDER_FALLBACK
        + SCRIPT_COMPLEXITY
        + SCRIPT_BOARD_MENU
        + SCRIPT_PROJECT_COMPLETION
        + SCRIPT_PLAN
        + SCRIPT_STAGE_STRIP
        + "  </script>\n"
        + "</body>\n"
        + "</html>\n"
    )


HTML = render_html()
