"""The project's completed flag on the board page: a badge in the header, and the User's switch (SYRD-924).

`GET /api/project-completion` says whether the project is marked complete, by whom, when and why, how many tickets are
in work, and since when nothing has been. The header shows "Project complete" while it is. The panel is the User's: a
reason, then "Mark project complete" or "Reopen project", sent as the User (`set_project_completed`). The database marks
a project complete only for the User; the Director may reopen one, never mark it.
"""

from __future__ import annotations

STYLE_PROJECT_COMPLETION = """    .project-complete-badge {
      margin-left: 10px;
      padding: 2px 8px;
      border-radius: 999px;
      font-size: 12px;
      font-weight: 600;
      vertical-align: middle;
      background: #1f7a3d;
      color: #fff;
    }
    .project-completion-panel {
      display: flex;
      flex-wrap: wrap;
      gap: 8px;
      align-items: center;
      font-size: 12px;
      margin-bottom: 10px;
    }
    .project-completion-panel input {
      flex: 1 1 220px;
      min-width: 0;
    }
    .project-completion-status {
      flex-basis: 100%;
      opacity: 0.85;
    }
"""

SCRIPT_PROJECT_COMPLETION = """    function projectCompletionLine(state) {
      if (state.completed) {
        return `Marked complete by ${state.changed_by} at ${state.changed_at}: "${state.reason}".` +
          (state.active ? ` ${state.active} ticket(s) are still in work.` : '');
      }
      if (state.active) return `Not marked complete. ${state.active} ticket(s) in work.`;
      const since = state.idle && state.idle.since ? ` since ${state.idle.since}` : '';
      return `Not marked complete, and no work is set up${since}: the Director is told, then you.`;
    }

    async function refreshProjectCompletion() {
      const badge = document.getElementById('projectCompleteBadge');
      const panel = document.getElementById('projectCompletionPanel');
      if (!badge || !panel) return;
      let state;
      try {
        const response = await fetch('/api/project-completion', { cache: 'no-store' });
        if (!response.ok) throw new Error(`HTTP ${response.status}`);
        state = await response.json();
      } catch (error) {
        return;  // An unreadable answer changes nothing the page shows.
      }
      if (!state.available) {
        badge.hidden = true;
        panel.hidden = true;
        return;
      }
      panel.hidden = false;
      badge.hidden = !state.completed;
      badge.title = state.completed ? `Marked complete by ${state.changed_by} at ${state.changed_at}: ${state.reason}` : '';
      panel.dataset.completed = state.completed ? 'true' : 'false';
      panel.querySelector('[data-project-complete]').disabled = Boolean(state.completed);
      panel.querySelector('[data-project-reopen]').disabled = !state.completed;
      panel.querySelector('.project-completion-status').textContent = projectCompletionLine(state);
    }

    async function sendProjectCompletion(completed) {
      const panel = document.getElementById('projectCompletionPanel');
      const status = panel.querySelector('.project-completion-status');
      const reason = panel.querySelector('[data-project-reason]');
      if (!reason.value.trim()) {
        status.textContent = 'Say why first: the reason is recorded with the change.';
        reason.focus();
        return;
      }
      status.textContent = 'Sending...';
      try {
        const answer = await sendBoardWrite('/api/tickets/actions/set_project_completed',
          { completed, reason: reason.value.trim() });
        const result = (answer && answer.project_completion) || {};
        reason.value = '';
        status.textContent = completed
          ? `Marked complete.${result.active ? ` ${result.active} ticket(s) are still in work.` : ''}`
          : 'Reopened: if no work is set up, the Director is told again.';
      } catch (error) {
        status.textContent = `The board refused this: ${error.message || error}`;
        return;
      }
      await refreshProjectCompletion();
    }

    function setupProjectCompletion() {
      const panel = document.getElementById('projectCompletionPanel');
      if (!panel) return;
      panel.querySelector('[data-project-complete]').addEventListener('click', () => sendProjectCompletion(true));
      panel.querySelector('[data-project-reopen]').addEventListener('click', () => sendProjectCompletion(false));
      refreshProjectCompletion();
      setInterval(refreshProjectCompletion, 30000);
    }
    setupProjectCompletion();
"""

MARKUP_PROJECT_BADGE = '<span id="projectCompleteBadge" class="project-complete-badge" hidden>Project complete</span>'

MARKUP_PROJECT_COMPLETION = """        <div id="projectCompletionPanel" class="project-completion-panel" aria-label="Project completion" hidden>
          <strong>Project</strong>
          <input data-project-reason type="text" maxlength="500" placeholder="Why (recorded)" aria-label="Reason">
          <button type="button" class="small" data-project-complete title="Only you can mark the project complete; the Director can reopen it">Mark project complete</button>
          <button type="button" class="small" data-project-reopen disabled title="Clear the flag: if no work is set up, the Director is told again">Reopen project</button>
          <span class="project-completion-status" role="status"></span>
        </div>
"""
