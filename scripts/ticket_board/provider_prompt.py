"""Whether a role's pane is stopped at a provider CLI's own question (SYRD-566).

A freshly started pane is recorded idle by the launcher before its CLI has drawn
anything, and Codex fires no hook until its first prompt. So until then the only
thing that can say whether the pane is ready for a ticket is its screen -- and a
screen that has stopped changing is not the same as a CLI ready for work. On otto
three of them were not:

* Codex's model-retirement notice ("Meet GPT-6 Sol ... 1. Try new model /
  2. Use existing model") stops an unattended start until somebody answers it;
* its folder-trust question and its sign-in menu do the same;
* `/new` asks "Where should the new conversation run? 1. Use current Git
  worktree / 2. Create new Git worktree", and the second moves the role out of
  its managed checkout.

Typing a ticket notice into any of them is worse than holding it: the notice
ends in Enter, which answers the question with whatever is highlighted. So a
pane showing one is never typed into, and the question is named, so a person
can answer it. Nothing here answers anything.

Every rule below comes from real screens, recorded offline in throwaway homes
(tests/fixtures/syrd566_provider_screens.json): Codex 0.162.0 and Claude Code
2.1.294, and GitHub Copilot CLI 1.0.101 (tests/fixtures/copilot-1.0.101), which
draws its questions inside a box. A question is a list of options, one of them under the selection
cursor, above a key-hint footer that tells you to press Enter -- "enter/esc
confirm", "enter select · esc back", "enter continue · esc back", "Press enter
to continue", "Enter to confirm · Esc to cancel". An ordinary prompt has no
such footer: Codex shows "? for shortcuts", Claude "? for shortcuts" under its
ruled box.
"""

from __future__ import annotations

import re
from dataclasses import dataclass

#: The selection cursor each CLI draws on the highlighted option.
CURSOR_GLYPHS = "›❯>▸❱"
_OPTION = re.compile(rf"^\s*(?P<cursor>[{CURSOR_GLYPHS}])?\s*(?:(?P<number>\d{{1,2}})\.\s+)?(?P<text>\S.*)$")
_ENTER = re.compile(r"\benter\b", re.IGNORECASE)
_HINT = re.compile(r"\b(?:esc|confirm|select|continue)\b", re.IGNORECASE)
#: The sides of a box a question is drawn in: GitHub Copilot CLI 1.0.101 draws
#: its folder-trust and permission questions as "│ ❯ 1. Yes … │" (SYRD-634,
#: tests/fixtures/copilot-1.0.101/screens).
_BOX_SIDES = re.compile(r"^(\s*)│ ?|\s*│\s*$")
#: How far above its footer a question's options may start.
_OPTION_ROWS = 24
#: SYRD-1021: Gemini CLI / agy inline feedback survey banner above the composer:
#: "How's the CLI experience so far? Help us improve: [1] Good [2] Fine [3] Bad [0] Skip".
_SURVEY_PREFIXES = ("how's the cli experience so far?", "how is the cli experience so far?")
_SURVEY_OPTION = re.compile(r"\[(?P<key>\d+)\]\s*(?P<label>[^\[\]]+?)(?=\s*\[\d+\]|\s*$)")
_SURVEY_LABEL = re.compile(r"^[A-Za-z][A-Za-z0-9 /-]{0,24}$")
_SURVEY_BOTTOM_ROWS = 10

PROVIDER_PROMPT_PREFIX = "provider_prompt:"


@dataclass(frozen=True)
class ProviderPrompt:
    kind: str
    options: tuple[str, ...]

    @property
    def reason(self) -> str:
        """The activity-gate reason a pane at this question is held under."""
        return PROVIDER_PROMPT_PREFIX + self.kind

    @property
    def description(self) -> str:
        return KINDS[self.kind][0]

    @property
    def remedy(self) -> str:
        return KINDS[self.kind][1]


#: What each recognised question is, and what a person does about it. Never
#: what Switchyard does: it answers none of them.
KINDS: dict[str, tuple[str, str]] = {
    "model_retirement": (
        "a model-retirement notice (its configured model is being replaced, and it asks whether to switch)",
        "answer it in the pane -- the first option switches the role to the new model, the second keeps the "
        "configured one -- or set the role to a current model and restart it",
    ),
    "folder_trust": (
        "a folder-trust question for its worktree",
        "trust the role's own worktree through the supported first-run step (`ticket-board-workflow prepare-role`), "
        "or answer it in the pane after checking the path it names is that role's managed worktree",
    ),
    "sign_in": (
        "a sign-in menu: the CLI has no credentials for this account",
        "sign the role's account in through first-run setup, then restart the role",
    ),
    "new_conversation_location": (
        "the `/new` menu asking where the new conversation should run",
        "press Esc, or choose \"Use current Git worktree\", in the pane: \"Create new Git worktree\" would move the role "
        "out of its managed checkout. Switchyard starts a fresh conversation with `/clear`, which asks nothing",
    ),
    # SYRD-735: Claude Code 2.1.318 asks this when a turn hits the account's usage limit (its StopFailure has run).
    "usage_limit": (
        "Claude's usage-limit menu: its account is out of quota",
        "press Esc in the pane, which chooses nothing -- the board does that itself while the role's provider is "
        "held -- and never \"Switch to usage credits\"; the hold delivers its work once the limit resets",
    ),
    # SYRD-1061: Antigravity CLI (agy 1.6.1+) opens a "Quota limit reached" menu below the composer with
    # "Upgrade your plan" highlighted first and footer "enter Select  esc Close".
    "agy_quota_limit": (
        "Antigravity CLI's quota-limit menu: its account is out of quota",
        "press Esc in the pane, which chooses nothing -- the board closes it with Esc automatically -- and never "
        "Enter (the first option is \"Upgrade your plan\")",
    ),
    # SYRD-1021: Gemini CLI / agy shows an inline experience survey above the input box.
    "feedback_survey": (
        "a CLI feedback survey (\"How's the CLI experience so far?\")",
        "press 0 (Skip) in the pane to dismiss it",
    ),
    "menu": (
        "an unanswered menu",
        "answer it in the pane",
    ),
}

#: Wording that names the question, as the recorded screens show it.
_MARKERS: tuple[tuple[str, tuple[str, ...]], ...] = (
    ("model_retirement", ("try new model", "use existing model")),
    ("folder_trust", ("trust this folder", "do you trust", "i trust this folder")),
    ("sign_in", ("sign in with chatgpt", "provide your own api key", "sign in with device code", "select login method",
                 "what account do you want to log into")),
    ("new_conversation_location", ("where should the new conversation run", "create new git worktree")),
    ("usage_limit", ("stop and wait for limit to reset",)),
)


def open_prompt(lines: list[str]) -> ProviderPrompt | None:
    """The question this screen is stopped at, or None when it is not asking one."""
    rows = [_BOX_SIDES.sub("", str(line)).rstrip() for line in lines]
    filled = [index for index, row in enumerate(rows) if row.strip()]
    footer = next((index for index in reversed(filled[-3:]) if _is_footer(rows[index])), None)
    if footer is not None:
        options = _options_above(rows, footer)
        if len(options) >= 2:
            text = " ".join(rows[max(0, footer - _OPTION_ROWS):footer + 1]).lower()
            footer_low = rows[footer].lower()
            if "quota limit reached" in text and "esc close" in footer_low:
                return ProviderPrompt("agy_quota_limit", tuple(options))
            kind = next((name for name, markers in _MARKERS if any(marker in text for marker in markers)), "menu")
            return ProviderPrompt(kind, tuple(options))
    return _inline_feedback_survey(rows, filled)


def _inline_feedback_survey(rows: list[str], filled: list[int]) -> ProviderPrompt | None:
    """Recognise Gemini CLI / agy's inline feedback survey banner above the composer (SYRD-1021).

    Restricted to the bottom chrome (`_SURVEY_BOTTOM_ROWS` non-empty rows) and
    requiring the line itself to start with the survey question (no prose,
    bullet, quote or prompt prefix) plus clean bracketed hotkey options
    including ``[0] Skip``, so transcript mentions of the survey never trigger.
    """
    tail = filled[-_SURVEY_BOTTOM_ROWS:]
    for pos, index in enumerate(tail):
        stripped = rows[index].strip()
        if not stripped.lower().startswith(_SURVEY_PREFIXES):
            continue
        parts = [stripped]
        for next_index in tail[pos + 1:pos + 3]:
            nxt = rows[next_index].strip()
            if nxt.count("─") >= 40 or nxt[:1] in CURSOR_GLYPHS or nxt[:1] in "╭╰┌└":
                break
            parts.append(nxt)
        combined = " ".join(parts)
        parsed = [(m.group("key"), m.group("label").strip()) for m in _SURVEY_OPTION.finditer(combined)]
        if len(parsed) >= 2 and all(_SURVEY_LABEL.fullmatch(label) for _, label in parsed) \
                and any(key == "0" and label.lower() == "skip" for key, label in parsed):
            return ProviderPrompt("feedback_survey", tuple(f"[{key}] {label}" for key, label in parsed))
    return None


def _options_above(rows: list[str], footer: int) -> list[str]:
    """The options of the list whose highlighted row is nearest above the footer.

    The list is the run of rows around the highlighted one, up to a blank row
    that does not lead to another numbered option. An option is a row whose text starts in the same column as the highlighted
    option's: Claude marks only the highlighted row ("❯ No, exit" over
    "  Yes, I trust this folder"), and Codex indents an option's description
    further than its label.
    """
    top = max(-1, footer - 1 - _OPTION_ROWS)
    cursor = next((index for index in range(footer - 1, top, -1)
                   if (match := _OPTION.match(rows[index])) and match.group("cursor")), None)
    if cursor is None:
        return []
    column = _label_column(rows[cursor])

    def continues(index: int, step: int) -> bool:
        # The list goes on through this row: it has text, or it is a gap before
        # another numbered option (Codex's sign-in menu spaces them out).
        if rows[index].strip():
            return True
        beyond = next((i for i in range(index + step, index + 3 * step, step) if top < i < footer and rows[i].strip()), None)
        return beyond is not None and _numbered_at(rows[beyond], column)

    start = cursor
    while start - 1 > top and continues(start - 1, -1):
        start -= 1
    end = cursor
    while end + 1 < footer and continues(end + 1, 1):
        end += 1
    return [_OPTION.match(rows[index]).group("text").strip() for index in range(start, end + 1)
            if rows[index].strip() and _label_column(rows[index]) == column]


def _numbered_at(row: str, column: int) -> bool:
    match = _OPTION.match(row)
    return bool(match and match.group("number")) and _label_column(row) == column


def _label_column(row: str) -> int:
    """Where an option row's label starts: after any cursor glyph, at its number if it has one."""
    match = _OPTION.match(row)
    if match is None:
        return -1
    return match.start("number") if match.group("number") else match.start("text")


def _is_footer(row: str) -> bool:
    return bool(_ENTER.search(row) and _HINT.search(row)) and not _OPTION.match(row).group("cursor")
