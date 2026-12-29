"""Write client calls kept beside write_client.py, so that file does not grow past its size limit.

Provider account holds (SYRD-672), the restore of a mistaken reopen (SYRD-746), the pause switch (SYRD-756) and the
research brief (SYRD-842), the plan gate's deliverable and scope change (SYRD-843), and reopening a project
(SYRD-924).
"""

from __future__ import annotations

from typing import Any


class ProviderAccountHoldWrites:
    """Mixed into TicketBoardWriteClient, whose `_post` sends each as the caller."""

    def hold_provider_account(self, runtime: str, *, reason: str, caller_role: str | None = None) -> dict[str, Any]:
        """Hold every role on a provider account by hand: a suspected safety refusal, with what was seen."""
        return self._post("/actions/hold_provider_account", {"runtime": runtime, "reason": reason}, caller_role=caller_role)

    def clear_provider_account_hold(self, runtime: str, *, reason: str, caller_role: str | None = None) -> dict[str, Any]:
        """End a provider account's safety hold, once the operator confirms it is safe, with who confirmed it."""
        return self._post("/actions/clear_provider_account_hold", {"runtime": runtime, "reason": reason},
                          caller_role=caller_role)


class WorkPauseWrites:
    """Mixed into TicketBoardWriteClient: the Director's pause switch (SYRD-756)."""

    def pause_work(self, mode: str, *, reason: str, caller_role: str | None = None) -> dict[str, Any]:
        """Pause all work -- drain or stop -- or change the standing pause's mode, with why."""
        return self._post("/actions/pause_work", {"mode": mode, "reason": reason}, caller_role=caller_role)

    def resume_work(self, *, reason: str = "", caller_role: str | None = None) -> dict[str, Any]:
        """End the pause, whichever mode, with why."""
        return self._post("/actions/resume_work", {"reason": reason}, caller_role=caller_role)

    def set_autonomous_mode(self, enabled: bool, *, reason: str = "", caller_role: str | None = None) -> dict[str, Any]:
        """Turn autonomous mode on or off (User or Director only, SYRD-1038)."""
        return self._post("/actions/set_autonomous_mode", {"enabled": enabled, "reason": reason},
                          caller_role=caller_role)


class ProjectCompletionWrites:
    """Mixed into TicketBoardWriteClient: the Director may reopen a project the User marked complete (SYRD-924). Only the
    User marks one complete, from its board page; there is no role command for that."""

    def reopen_project(self, *, reason: str, caller_role: str | None = None) -> dict[str, Any]:
        """Clear the project's completed flag, with why; its empty-board notices re-arm."""
        return self._post("/actions/set_project_completed", {"completed": False, "reason": reason},
                          caller_role=caller_role)


class TicketRepairWrites:
    """Mixed into TicketBoardWriteClient, whose `_ticket_action` sends each as the caller."""

    def restore_reopened(self, ticket_id: str, *, reason: str, caller_role: str | None = None) -> dict[str, Any]:
        """Put back the closed disposition a mistaken reopen took away, as the board recorded it (SYRD-746)."""
        return self._ticket_action(ticket_id, "restore_reopened", {"reason": reason}, caller_role=caller_role)

    def set_research_brief(self, ticket_id: str, *, question: str, timebox: int | str, usable_answer: str,
                           new_topic: bool = False, caller_role: str | None = None) -> dict[str, Any]:
        """The Director's research brief -- question, timebox, usable answer -- which makes a research ticket (SYRD-842),
        and whether its topic has nothing to do with the research before it (SYRD-1260)."""
        return self._ticket_action(ticket_id, "set_research_brief",
                                   {"question": question, "timebox": timebox, "usable_answer": usable_answer,
                                    **({"new_topic": True} if new_topic else {})},
                                   caller_role=caller_role)

    def set_ticket_deliverable(self, ticket_id: str, *, deliverable: str = "", unplanned_reason: str = "",
                               caller_role: str | None = None) -> dict[str, Any]:
        """The approved plan's deliverable a ticket serves, or unplanned with a reason (SYRD-843)."""
        return self._ticket_action(ticket_id, "set_ticket_deliverable",
                                   {"deliverable": deliverable, "unplanned_reason": unplanned_reason},
                                   caller_role=caller_role)

    def request_scope_change(self, ticket_id: str, *, reason: str, caller_role: str | None = None) -> dict[str, Any]:
        """A plan ticket for the plan owner, which the ticket then waits on: the Director never edits the plan (SYRD-843)."""
        return self._ticket_action(ticket_id, "request_scope_change", {"reason": reason}, caller_role=caller_role)

    def set_complexity(
        self,
        ticket_id: str,
        *,
        complexity: int | None = None,
        reason: str = "",
        clear: bool = False,
        allow_fable: bool | None = None,
        caller_role: str | None = None,
    ) -> dict[str, Any]:
        """Director or User: set (1-3 with reason) or clear per-ticket complexity; User alone may enable Fable (SYRD-1036)."""
        payload: dict[str, Any] = {"reason": reason}
        if clear:
            payload["clear"] = True
        elif complexity is not None:
            payload["complexity"] = complexity
        if allow_fable is not None:
            payload["allow_fable"] = bool(allow_fable)
        return self._ticket_action(ticket_id, "set_complexity", payload, caller_role=caller_role)

    def set_caused_by(self, ticket_id: str, *, cause: str | None, commit: str | None = None,
                      caller_role: str | None = None) -> dict[str, Any]:
        """SYRD-1232: the ticket and commit that caused this one (the causing ticket's commit by default), or neither."""
        payload = {"clear": True} if cause is None else {"cause": cause, **({"commit": commit} if commit else {})}
        return self._ticket_action(ticket_id, "set_caused_by", payload, caller_role=caller_role)

    def restart_attempt(self, ticket_id: str, *, reason: str, problems: int | None = None, review_effort: str | None = None,
                        caller_role: str | None = None) -> dict[str, Any]:
        """SYRD-1262: the attempt is not worth repairing; it is done again from main, on a stronger model."""
        measured = {"problems": problems, "review_effort": review_effort}
        return self._ticket_action(ticket_id, "restart_attempt",
                                   {"reason": reason, **{key: value for key, value in measured.items() if value is not None}},
                                   caller_role=caller_role)

    def set_size(self, ticket_id: str, *, size: str | None, reason: str, caller_role: str | None = None) -> dict[str, Any]:
        """Director or User: a ticket's size, small, medium or large, or none, with why (SYRD-1090)."""
        return self._ticket_action(ticket_id, "set_size", {"reason": reason, **({"size": size} if size else {"clear": True})},
                                   caller_role=caller_role)

    def set_complexity_config(
        self,
        *,
        mappings: dict[str, Any] | None = None,
        fable_enabled: bool | None = None,
        past_cases_enabled: bool | None = None,
        reason: str = "",
        caller_role: str | None = None,
    ) -> dict[str, Any]:
        """Director or User: update project complexity mappings or past-cases toggle; User alone may enable Fable (SYRD-1036, SYRD-1037)."""
        payload: dict[str, Any] = {"reason": reason}
        if mappings is not None:
            payload["mappings"] = mappings
        if fable_enabled is not None:
            payload["fable_enabled"] = bool(fable_enabled)
        if past_cases_enabled is not None:
            payload["past_cases_enabled"] = bool(past_cases_enabled)
        return self._post("/actions/set_complexity_config", payload, caller_role=caller_role)
