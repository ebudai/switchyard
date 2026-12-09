#!/usr/bin/env python3
"""Regression test: board cards show assignee during Implementation and Audit."""

from __future__ import annotations

import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from scripts.ticket_board.frontend import HTML


def main() -> int:
    assert ".card-assignee" in HTML
    assert ".card-assignee-value" in HTML
    assert ".card-assignee-label" not in HTML
    assert "assigneeLabel.textContent" not in HTML
    assert "function roleLabel(role)" in HTML
    assert "assigneeValue.textContent = roleLabel(ticket.assignee);" in HTML
    assert "buildOption(assigneeInput, assignee, roleLabel(assignee))" in HTML
    # SYRD-598: the detail shows the owner; changing it is a confirmed reassignment, not a select.
    assert "buildOption(assigneeSelect, assignee, roleLabel(assignee))" not in HTML
    assert "assigneeValue.setAttribute('data-detail-assignee', ticket.assignee);" in HTML
    assert "titleWrap.append(idEl, titleEl);" in HTML
    assert "function ticketIsAuditStage(ticket)" in HTML
    assert "function ticketShowsCardAssignee(ticket)" in HTML
    assert "if (ticketShowsCardAssignee(ticket) && roleLabel(ticket.assignee)) {" in HTML
    assert "titleWrap.appendChild(assigneeLine);" in HTML
    assert "titleWrap.append(idEl, titleEl, assigneeLine);" not in HTML
    assert "stateTag.textContent = stateLabel(ticket.state);" not in HTML
    assert "card.append(top, tags, badges);" not in HTML
    assert "advanceButton.textContent = `Advance -> ${stateLabel(nextState)}`;" not in HTML
    assert "stateSelect.addEventListener('change'" not in HTML
    print("board_card_assignee_test: ok")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
