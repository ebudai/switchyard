"""Board UI complexity display, User edit controls (including Fable opt-in), and report strip (SYRD-1036).

The calibration reminder is the Director's notice, not a box here: it asks a question a reader of the page cannot answer
(SYRD-1100).
"""

from __future__ import annotations

STYLE_COMPLEXITY = """    .complexity-report-strip {
      display: flex;
      flex-wrap: wrap;
      gap: 6px;
      align-items: center;
      margin-bottom: 10px;
      font-size: 12px;
    }
    .complexity-chip {
      display: inline-flex;
      gap: 5px;
      align-items: center;
      padding: 2px 8px;
      border-radius: 999px;
      border: 1px solid rgba(128, 128, 128, 0.35);
      background: rgba(128, 128, 128, 0.08);
    }
    .detail-complexity-box {
      border: 1px solid rgba(128, 128, 128, 0.25);
      border-radius: 8px;
      padding: 10px;
      margin: 8px 0;
      font-size: 13px;
    }
    .detail-complexity-form {
      display: flex;
      flex-wrap: wrap;
      gap: 6px;
      align-items: center;
      margin-top: 8px;
    }
    .detail-complexity-form input[type="text"] {
      flex: 1 1 220px;
      min-width: 180px;
    }
"""

MARKUP_COMPLEXITY = """        <div id="complexityReportStrip" class="complexity-report-strip" aria-label="Complexity and token usage" hidden></div>
"""

SCRIPT_COMPLEXITY = """    function renderComplexityDetail(ticket, draftFields = null) {
      const wrap = document.createElement('div');
      wrap.className = 'detail-complexity-box';
      wrap.setAttribute('data-complexity-panel', '');
      const header = document.createElement('div');
      header.className = 'field-label';
      header.textContent = 'Complexity (1-3, reasoning demand)';
      wrap.appendChild(header);

      const cx = (ticket && ticket.complexity) || null;
      const summary = document.createElement('div');
      summary.setAttribute('data-complexity-summary', '');
      if (cx && cx.level != null) {
        const who = cx.set_by ? ` (set by ${cx.set_by})` : '';
        const fable = cx.allow_fable ? ' [Fable enabled by User]' : '';
        const why = cx.reason ? `: ${cx.reason}` : '';
        summary.textContent = `Level ${cx.level}${who}${fable}${why}`;
      } else if (cx && cx.unrated_reason) {
        summary.textContent = `Unrated (${cx.unrated_reason}) -- runs on configured model`;
      } else {
        summary.textContent = 'Unrated -- runs on configured model';
      }
      wrap.appendChild(summary);

      // SYRD-1090: how many model calls the ticket needs, beside how much reasoning. The Director sets it by command.
      const size = (ticket && ticket.size) || null;
      if (size) {
        const lines = [];
        if (size.size) lines.push(`Size: ${size.size} (set by ${size.set_by}): ${size.reason || ''}`);
        else if (size.unsized_reason) lines.push(`Size: none (${size.unsized_reason})`);
        if (size.warning) lines.push(`Size limit: ${size.warning}`);
        if (size.measured_size) {
          const judged = size.outcome ? `; estimated ${size.estimated_size}: ${size.outcome}` : '';
          lines.push(`Measured size: ${size.measured_size} (${size.measured_calls} implementer calls${judged})`);
        }
        lines.forEach((text) => {
          const line = document.createElement('div');
          line.setAttribute('data-ticket-size', '');
          line.textContent = text;
          wrap.appendChild(line);
        });
      }

      if (cx && cx.applied) {
        const app = document.createElement('div');
        app.className = 'meta';
        app.setAttribute('data-complexity-applied', '');
        if (cx.applied.applied) {
          const eff = cx.applied.effort ? ` effort=${cx.applied.effort}` : '';
          app.textContent = `Applied on ${cx.applied.role}: ${cx.applied.runtime || ''} / ${cx.applied.model || ''}${eff}`;
        } else if (cx.applied.ignored_reason) {
          app.textContent = `Ignored on ${cx.applied.role}: ${cx.applied.ignored_reason}`;
        }
        if (app.textContent) wrap.appendChild(app);
      }

      if (cx && (cx.verdicts || []).length) {
        const latest = cx.verdicts[cx.verdicts.length - 1];
        const vEl = document.createElement('div');
        vEl.className = 'meta';
        vEl.setAttribute('data-complexity-verdict', '');
        const raised = latest.raised_to ? `, raised to ${latest.raised_to}` : '';
        vEl.textContent = `Audit calibration: ${latest.verdict} (needed ${latest.needed_complexity}${raised})`;
        wrap.appendChild(vEl);
      }

      if (cx && cx.usage_summary && cx.usage_summary.cost_usd != null) {
        const costEl = document.createElement('div');
        costEl.className = 'meta';
        costEl.setAttribute('data-complexity-cost', '');
        costEl.textContent = `Cost: $${Number(cx.usage_summary.cost_usd).toFixed(2)}`;
        wrap.appendChild(costEl);
      }

      if (cx && cx.usage_summary && cx.usage_summary.implementer_tokens_unknown) {
        const unknownEl = document.createElement('div');
        unknownEl.className = 'meta';
        unknownEl.setAttribute('data-complexity-unknown', '');
        unknownEl.textContent = "The implementer's token count is unknown, so this ticket is not in the average.";
        wrap.appendChild(unknownEl);
      }

      if (cx && cx.usage_summary && cx.usage_summary.sessions) {
        const u = cx.usage_summary;
        const uEl = document.createElement('div');
        uEl.className = 'meta';
        uEl.setAttribute('data-complexity-usage', '');
        if (u.total_tokens) {
          uEl.textContent = `Tokens: ${Number(u.total_tokens).toLocaleString()} total ` +
            `(in ${Number(u.input_tokens || 0).toLocaleString()}, cached ${Number(u.cached_input_tokens || 0).toLocaleString()}, ` +
            `out ${Number(u.output_tokens || 0).toLocaleString()}, reasoning ${Number(u.reasoning_tokens || 0).toLocaleString()}; ` +
            `${u.sessions} session(s))`;
        } else if (u.allowance_buckets && Object.keys(u.allowance_buckets).length) {
          const bStr = Object.entries(u.allowance_buckets).map(([k, v]) => `${k}=${v}`).join(', ');
          uEl.textContent = `Allowance usage: ${bStr} (${u.sessions} session(s))`;
        }
        if (uEl.textContent) wrap.appendChild(uEl);
      }

      const form = document.createElement('div');
      form.className = 'detail-complexity-form';
      const levelSelect = document.createElement('select');
      levelSelect.setAttribute('aria-label', 'Complexity level');
      [
        ['', 'Unrated (clear)'],
        ['1', '1 - straightforward / mechanical'],
        ['2', '2 - moderate design / cross-module'],
        ['3', '3 - hard / subtle reasoning'],
      ].forEach(([val, text]) => {
        const opt = document.createElement('option');
        opt.value = val;
        opt.textContent = text;
        if ((cx && cx.level != null ? String(cx.level) : '') === val) opt.selected = true;
        levelSelect.appendChild(opt);
      });
      const reasonInput = document.createElement('input');
      reasonInput.type = 'text';
      reasonInput.maxLength = 300;
      reasonInput.placeholder = 'One-line reason about reasoning demand (required for 1-3)';
      reasonInput.value = (cx && cx.reason) || '';

      const fableLabel = document.createElement('label');
      fableLabel.style.display = 'inline-flex';
      fableLabel.style.alignItems = 'center';
      fableLabel.style.gap = '4px';
      const fableBox = document.createElement('input');
      fableBox.type = 'checkbox';
      fableBox.checked = Boolean(cx && cx.allow_fable);
      fableLabel.append(fableBox, document.createTextNode('Allow Fable (User only)'));
      const fields = [[levelSelect, 'complexityLevel'], [reasonInput, 'complexityReason'], [fableBox, 'complexityFable']];
      // SYRD-1311: inputs and presses are numbered in one order, so each save knows what was typed since its own press.
      const nextNumber = () => (state.complexityNumber = (state.complexityNumber || 0) + 1);
      const thisVisit = () => (state.complexityVisit?.ticketId === ticket.id ? state.complexityVisit : null);
      const startVisit = () => thisVisit() || (state.complexityVisit = { ticketId: ticket.id, typed: {} });
      // The saves under way are the ticket's, not the visit's: one goes on after the ticket is left.
      const saves = ((state.complexitySaves ||= {})[ticket.id] ||= { pending: 0, applied: 0 });
      if (draftFields) {  // SYRD-1293: what is half set here survives a redraw
        bindDetailDraftField(draftFields, levelSelect, 'complexityLevel', levelSelect.value);
        bindDetailDraftField(draftFields, reasonInput, 'complexityReason', reasonInput.value);
        bindDetailDraftField(draftFields, fableBox, 'complexityFable', fableBox.checked ? 'true' : 'false');
      }
      // SYRD-1311: the draft holds only what differs from the board it was drawn with, and a board load from before or
      // after a save can draw the typed value as the board's own. So what was typed during a save is put back from the
      // record on every draw, until a later save takes it.
      fields.forEach(([field, key]) => {
        const typed = thisVisit()?.typed[key];
        if (typed?.duringSave) setDetailDraftFieldValue(field, typed.value);
      });

      const saveBtn = document.createElement('button');
      saveBtn.type = 'button';
      saveBtn.textContent = 'Save Complexity';
      const statusEl = document.createElement('div');
      statusEl.className = 'meta';
      // SYRD-1294: the answer stays through a redraw, until a field is changed or the ticket is left. A save under
      // way can be answered after the page was drawn again, so the answer goes on the line the page shows now.
      const liveLine = () => (state.selectedId === ticket.id
        ? detailContentEl.querySelector('[data-complexity-panel] > .meta') : null);
      const answerTo = (text) => {
        state.complexityAnswer = { ticketId: ticket.id, text };
        const line = liveLine();
        if (line) line.textContent = text;
      };
      if (state.complexityAnswer?.ticketId === ticket.id) {
        statusEl.textContent = state.complexityAnswer.text;
      }
      // SYRD-1311: an input is a change by the person. A change event is also reported when a redraw takes the focused
      // field away, so only input counts.
      fields.forEach(([field, key]) => {
        field.addEventListener('input', () => {
          startVisit().typed[key] = { number: nextNumber(), value: detailDraftFieldValue(field), duringSave: saves.pending > 0 };
          state.complexityAnswer = null;
          const line = liveLine();
          if (line) line.textContent = '';
        });
      });

      saveBtn.addEventListener('click', async () => {
        const val = levelSelect.value;
        const reason = reasonInput.value.trim();
        const payload = val === ''
          ? { clear: true, reason, allow_fable: fableBox.checked }
          : { complexity: Number(val), reason, allow_fable: fableBox.checked };
        if (val !== '' && !reason) {
          answerTo('A one-line reason is required when setting complexity.');
          return;
        }
        // SYRD-1311: what the board will hold is read at the press; a clear stores no reason.
        const saved = {
          complexityLevel: val, complexityReason: val === '' ? '' : reason, complexityFable: String(fableBox.checked),
        };
        const pressed = nextNumber();
        saves.pending += 1;
        answerTo('Saving...');
        try {
          try {
            if (typeof sendBoardWrite === 'function') {
              await sendBoardWrite(`/api/tickets/${encodeURIComponent(ticket.id)}/actions/set_complexity`, payload);
            } else {
              const response = await fetch(`/api/tickets/${encodeURIComponent(ticket.id)}/actions/set_complexity`, {
                method: 'POST',
                headers: { 'Content-Type': 'application/json' },
                body: JSON.stringify(payload),
              });
              if (!response.ok) throw new Error(await response.text());
            }
          } finally {
            saves.pending -= 1;
          }
          // SYRD-1311: a field typed in since this press, on the page shown now, keeps what it shows. Any other field
          // takes the saved value, and the record forgets what was typed in it, which this press sent. A field typed
          // since stays on record even where it shows what was saved: a later press still under way may have sent
          // something else. An answer older than one already taken changes nothing.
          if (saves.applied < pressed) {
            const now = thisVisit();
            const taken = {};
            let allTaken = true;
            Object.keys(saved).forEach((key) => {
              const since = now?.typed[key]?.number > pressed;
              const shown = since ? detailContentEl.querySelector(`[data-draft-key="${key}"]`) : null;
              if (!since && now) delete now.typed[key];
              if (!shown || detailDraftFieldValue(shown) === saved[key]) taken[key] = saved[key];
              else allTaken = false;
            });
            saves.applied = pressed;
            markDetailDraftFieldsSaved(ticket.id, taken);
            answerTo(allTaken ? 'Saved.' : 'Part saved: a field changed while the save was under way.');
          }
          if (typeof requestBoardReload === 'function') await requestBoardReload();
          if (typeof refreshComplexityReport === 'function') await refreshComplexityReport();
        } catch (error) {
          answerTo(String(error && error.message ? error.message : error));
        }
      });

      form.append(levelSelect, reasonInput, fableLabel, saveBtn);
      wrap.append(form, statusEl);
      return wrap;
    }

    async function refreshComplexityReport() {
      const strip = document.getElementById('complexityReportStrip');
      if (!strip) return;
      let report;
      try {
        const response = await fetch('/api/complexity-report', { cache: 'no-store' });
        if (!response.ok) return;
        report = await response.json();
      } catch (error) {
        return;
      }
      const totals = (report && report.totals) || {};
      const byLevel = (report && report.by_level) || {};
      if (totals.rated_tickets > 0 || totals.total_tokens > 0 || totals.audit_verdicts > 0) {
        const label = document.createElement('strong');
        label.textContent = 'By complexity:';
        const nodes = [label];
        ['1', '2', '3', 'unrated'].forEach((bucket) => {
          const row = byLevel[bucket];
          if (!row || !row.tickets) return;
          const chip = document.createElement('span');
          chip.className = 'complexity-chip';
          chip.dataset.complexityLevel = bucket;
          const passed = row.first_pass_rate == null ? ''
            : `, ${Math.round(row.first_pass_rate * 100)}% passed review first time`;
          const tokens = row.tokens || {};
          const unknown = (tokens.unknown_ticket_ids || []).length;
          let spent = '';
          if (tokens.avg_total_tokens_per_ticket != null) {
            const n = tokens.tickets_with_tokens;
            const average = new Intl.NumberFormat('en', { notation: 'compact', compactDisplay: 'long', maximumSignificantDigits: 3 })
              .format(tokens.avg_total_tokens_per_ticket);
            spent = `, about ${average} tokens per ticket (average of ${n})`;
          }
          const name = bucket === 'unrated' ? 'Unrated' : `Level ${bucket}`;
          chip.textContent = `${name}: ${row.tickets} ticket${row.tickets === 1 ? '' : 's'}${passed}${spent}` +
            (unknown ? `, ${unknown} finished with no token count` : '');
          if (unknown) chip.title = `No token count: ${tokens.unknown_ticket_ids.join(', ')}`;
          nodes.push(chip);
        });
        strip.replaceChildren(...nodes);
        strip.hidden = nodes.length <= 1;
      } else {
        strip.hidden = true;
        strip.replaceChildren();
      }
    }

    function setupComplexityReport() {
      if (!document.getElementById('complexityReportStrip')) return;
      refreshComplexityReport();
      setInterval(refreshComplexityReport, 20000);
    }
    setupComplexityReport();
"""
