#!/usr/bin/env python3
"""Regression test: tenant and qualified cross-tenant references render as ticket links."""

from __future__ import annotations

import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from scripts.ticket_board.frontend import HTML


def main() -> int:
    assert r"const TICKET_REF_PATTERN = /\b(?:[a-z0-9_]+:)?([A-Z][A-Z0-9]*-\d+)\b/ig;" in HTML
    assert "function buildTicketReference(ticketId, label = ticketId)" in HTML
    assert "openDetail(normalizedId);" in HTML
    assert "function appendLinkedTicketText(container, text)" in HTML
    assert r"const lines = source.split(/\r?\n/);" in HTML
    assert "function linkedPreview(label, text, emptyText = '(none)')" in HTML
    assert "function linkedTicketRow(ticketIds)" in HTML
    assert "body.appendChild(linkedTextBlock(ticket.body, '(no body)'));" in HTML
    assert "linkedPreview('Rendered Preview', ticket.implementation, '(no implementation yet)')" in HTML
    assert "linkedPreview('Rendered Preview', ticket.audit_prompt, '(no audit notes yet)')" in HTML
    assert "blockedByLinksLabel.textContent = 'Linked Tickets';" in HTML
    assert "renderSafeMarkdown(comment.text, { ticketLinks: true, copyableCode: true })" in HTML
    assert "function mdAppendTicketRefs(parent, text)" in HTML
    assert "commentUrgent.type = 'checkbox';" in HTML
    assert "await submitComment(ticket.id, commentWho.value, commentText.value, null, commentUrgent.checked);" in HTML
    assert "urgent: !!patch.comment.urgent" in HTML
    assert "comment-urgent-marker" in HTML
    assert "reference.disabled = true;" in HTML
    assert "buildTicketReference(match[1], match[0])" in HTML
    start = HTML.index("const lines = source.split(")
    segment = HTML[start:start + 40]
    assert "\r" not in segment
    assert [hex(ord(ch)) for ch in segment[27:35]] == ["0x2f", "0x5c", "0x72", "0x3f", "0x5c", "0x6e", "0x2f", "0x29"]
    print("ticket_reference_links_test: ok")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
