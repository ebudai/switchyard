"""Autonomous mode toggle and status banner on the board page (SYRD-1038).

`GET /api/autonomous-mode` says whether autonomous mode is on, whether the board is paused (drain wins), who enabled
it, when, why, and which tickets have been released under it. While it is on, the page shows an alert banner. The
inline control lets the User toggle autonomous mode on and off from the board page without asking the Director
(`set_autonomous_mode`); the database admits only the User and the Director and records every change in the board's
audit.
"""

from __future__ import annotations

STYLE_AUTONOMOUS_MODE = """    .autonomous-mode {
      display: grid;
      gap: 8px;
      margin-bottom: 10px;
    }
    .autonomous-mode[hidden] { display: none; }
    .autonomous-mode-panel {
      display: flex;
      flex-wrap: wrap;
      gap: 8px;
      align-items: center;
      font-size: 12px;
    }
    .autonomous-mode-panel input {
      flex: 1 1 220px;
      min-width: 0;
    }
    .autonomous-mode-pill {
      display: inline-flex;
      align-items: center;
      padding: 2px 8px;
      border-radius: 999px;
      border: 1px solid rgba(128, 128, 128, 0.35);
      background: rgba(128, 128, 128, 0.08);
      font-weight: 600;
    }
    .autonomous-mode-pill.is-on {
      border-color: #d97706;
      background: rgba(217, 119, 6, 0.18);
    }
    .autonomous-mode-status {
      flex-basis: 100%;
      opacity: 0.85;
    }
"""

SCRIPT_AUTONOMOUS_MODE = """    let autonomousModeState = { available: false, enabled: false, paused: false, session: null };

    function autonomousModeLine(state) {
      const session = state.session || {};
      const released = session.released || [];
      const tickets = released.length
        ? released.map((r) => `${r.ticket_id} (${r.stage})`).join(', ')
        : 'none yet';
      const pausedNote = state.paused
        ? ' Board is paused (drain wins): nothing starts until work resumes.'
        : ' Implementers in Director-owned review stages are released to start queued work.';
      return `Enabled by ${session.began_by || 'user'} at ${session.began_at || ''}: "${session.reason || ''}".` +
        `${pausedNote} Released: ${tickets}. Turns off automatically on the Director\\'s first board write.`;
    }

    async function refreshAutonomousMode() {
      const wrap = document.getElementById('autonomousModeWrap');
      const banner = document.getElementById('autonomousModeBanner');
      const panel = document.getElementById('autonomousModePanel');
      if (!wrap || !banner || !panel) return;
      let state;
      try {
        const response = await fetch('/api/autonomous-mode', { cache: 'no-store' });
        if (!response.ok) throw new Error(`HTTP ${response.status}`);
        state = await response.json();
      } catch (error) {
        return;  // An unreadable answer changes nothing the page shows.
      }
      if (!state || !state.available) {
        wrap.hidden = true;
        return;
      }
      autonomousModeState = state;
      wrap.hidden = false;
      const on = Boolean(state.enabled);
      if (on && state.session) {
        const title = document.createElement('strong');
        title.textContent = state.paused ? 'Autonomous mode: ON (paused -- drain wins)' : 'Autonomous mode: ON';
        const body = document.createElement('div');
        body.textContent = autonomousModeLine(state);
        banner.replaceChildren(title, body);
        banner.hidden = false;
      } else {
        banner.hidden = true;
        banner.replaceChildren();
      }
      panel.dataset.enabled = on ? 'true' : 'false';
      const pill = panel.querySelector('[data-autonomous-pill]');
      if (pill) {
        pill.textContent = on ? 'On' : 'Off';
        pill.classList.toggle('is-on', on);
      }
      const toggle = panel.querySelector('[data-autonomous-toggle]');
      if (toggle) {
        toggle.setAttribute('aria-checked', on ? 'true' : 'false');
        toggle.textContent = on ? 'Turn off' : 'Turn on';
      }
    }

    async function toggleAutonomousMode() {
      const panel = document.getElementById('autonomousModePanel');
      const status = panel.querySelector('.autonomous-mode-status');
      const reason = panel.querySelector('[data-autonomous-reason]');
      const toggle = panel.querySelector('[data-autonomous-toggle]');
      const nextEnabled = !Boolean(autonomousModeState && autonomousModeState.enabled);
      if (nextEnabled && !reason.value.trim()) {
        status.textContent = 'Say why first: the reason is recorded with the switch.';
        reason.focus();
        return;
      }
      if (toggle) toggle.disabled = true;
      status.textContent = 'Sending...';
      try {
        const answer = await sendBoardWrite('/api/tickets/actions/set_autonomous_mode',
          { enabled: nextEnabled, reason: reason.value.trim() });
        const result = (answer && answer.autonomous_mode) || {};
        reason.value = '';
        if (nextEnabled) {
          status.textContent = result.paused
            ? 'Autonomous mode turned on (board is paused; drain wins until work resumes).'
            : `Autonomous mode turned on (${result.released || 0} ticket(s) released).`;
        } else {
          status.textContent = 'Autonomous mode turned off.';
        }
      } catch (error) {
        status.textContent = `The board refused this: ${error.message || error}`;
      } finally {
        if (toggle) toggle.disabled = false;
      }
      await refreshAutonomousMode();
      if (typeof loadBoard === 'function') {
        try { await loadBoard(); } catch (_err) { /* ignore refresh error */ }
      }
    }

    function setupAutonomousMode() {
      const panel = document.getElementById('autonomousModePanel');
      if (!panel) return;
      const toggle = panel.querySelector('[data-autonomous-toggle]');
      if (toggle) toggle.addEventListener('click', () => toggleAutonomousMode());
      refreshAutonomousMode();
      setInterval(refreshAutonomousMode, 15000);
    }
    setupAutonomousMode();
"""

MARKUP_AUTONOMOUS_MODE = """        <div id="autonomousModeWrap" class="autonomous-mode" hidden>
          <div id="autonomousModeBanner" class="alert alert-blocked" role="alert" hidden></div>
          <div id="autonomousModePanel" class="autonomous-mode-panel" data-enabled="false" aria-label="Autonomous mode">
            <strong>Autonomous mode</strong>
            <span class="autonomous-mode-pill" data-autonomous-pill>Off</span>
            <input data-autonomous-reason type="text" maxlength="500" placeholder="Why (recorded; optional to turn off)" aria-label="Autonomous mode reason">
            <button type="button" class="small" role="switch" aria-checked="false" data-autonomous-toggle title="Release implementers' serial hold in Director-owned review stages while the Director is out of quota; turns off automatically on the Director's first board write">Turn on</button>
            <span class="autonomous-mode-status" role="status"></span>
          </div>
        </div>
"""
