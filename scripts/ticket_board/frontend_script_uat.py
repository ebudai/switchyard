"""The User's UAT panel at the top of a ticket in User Review (SYRD-629).

What the User needs to do, what they should see, and what to choose then -- the
Director's structured instructions -- before anything else on the ticket, with
a box for a question or an observation and the three things the User can do
with it: Ask Director (the ticket stays), Accept, Send to Director. Each says in
its confirmation where the ticket goes and who acts next. A ticket without
current instructions shows the Director's latest explicit UAT request, if one
can be identified, or says plainly that the Director must prepare the steps.
Markdown links in that text open their http or https target; any other link,
and anything inside code, stays the text it is (SYRD-729).

Accept takes what is in the box too: it is posted as the User's comment by the
acceptance itself, in the same write, and the Director's notice for the
accepted ticket carries it (SYRD-838). A refusal of any of the three is said
in the panel, and the box keeps what was typed.
"""

SCRIPT_UAT = r"""
    // A Markdown link, [label](target): the target may hold balanced parentheses, never whitespace (SYRD-729).
    const UAT_LINK = /\[([^\[\]\n]+)\]\(([^()\s]*(?:\([^()\s]*\)[^()\s]*)*)\)/g;

    // Whether a link may open its target: an absolute http or https URL, nothing else.
    function uatLinkSafe(target) {
      try {
        return ['http:', 'https:'].includes(new URL(target).protocol);
      } catch (failure) {
        return false;
      }
    }

    // Plain text, its safe Markdown links made anchors: label and target set as text and an attribute, never markup.
    // A link with any other target stays its own text.
    function uatLinkedText(fragment, text) {
      let shown = 0;
      for (const match of text.matchAll(UAT_LINK)) {
        if (!uatLinkSafe(match[2])) {
          continue;
        }
        if (match.index > shown) {
          fragment.appendChild(document.createTextNode(text.slice(shown, match.index)));
        }
        const link = document.createElement('a');
        link.setAttribute('href', match[2]);
        link.target = '_blank';
        link.rel = 'noopener noreferrer';
        link.textContent = match[1];
        fragment.appendChild(link);
        shown = match.index + match[0].length;
      }
      if (shown < text.length) {
        fragment.appendChild(document.createTextNode(text.slice(shown)));
      }
    }

    // Text with its commands kept literal and copyable: ```fenced``` blocks and `inline` code (SYRD-629), and its
    // links outside them clickable (SYRD-729).
    function uatRichText(text) {
      const fragment = document.createDocumentFragment();
      String(text || '').split('```').forEach((segment, index) => {
        if (index % 2 === 1) {
          const block = document.createElement('div');
          block.className = 'uat-code-block';
          const pre = document.createElement('pre');
          const code = document.createElement('code');
          code.textContent = segment.replace(/^[a-z]*\n/, '').replace(/\n$/, '');
          pre.appendChild(code);
          const copy = document.createElement('button');
          copy.type = 'button';
          copy.className = 'uat-copy';
          copy.textContent = 'Copy';
          copy.addEventListener('click', async () => {
            try {
              await navigator.clipboard.writeText(code.textContent);
              copy.textContent = 'Copied';
            } catch (failure) {
              copy.textContent = 'Select and copy';
            }
          });
          block.append(pre, copy);
          fragment.appendChild(block);
          return;
        }
        segment.split('`').forEach((piece, inner) => {
          if (inner % 2 === 1) {
            const code = document.createElement('code');
            code.textContent = piece;
            fragment.appendChild(code);
          } else if (piece) {
            uatLinkedText(fragment, piece);
          }
        });
      });
      return fragment;
    }

    // The Director's latest comment that is explicitly a UAT request, for a ticket with no structured steps.
    function uatLegacyRequest(ticket) {
      return (ticket.comments || []).filter((comment) => comment.who === 'director'
        && /^\s*(\*\*)?\s*(user\s+)?UAT\b/i.test(comment.text || '')).pop() || null;
    }

    // The User's latest question and the Director's comments after it: after the question's own comment, since
    // timestamps are whole seconds and an earlier note can share the question's.
    function uatLatestQuestion(ticket) {
      const questions = (ticket.uat && ticket.uat.questions) || [];
      const question = questions[questions.length - 1];
      if (!question) {
        return null;
      }
      const comments = ticket.comments || [];
      const asked = comments.map((comment) => comment.who === 'user'
        && comment.text === `Question for the Director: ${question.question}`).lastIndexOf(true);
      const replies = (asked >= 0 ? comments.slice(asked + 1)
        : comments.filter((comment) => String(comment.ts || '') > String(question.asked_at || '')))
        .filter((comment) => comment.who === 'director');
      return { question, replies };
    }

    function uatSection(className, heading, body) {
      const section = document.createElement('div');
      section.className = className;
      if (heading) {
        const title = document.createElement('div');
        title.className = 'uat-part-label';
        title.textContent = heading;
        section.appendChild(title);
      }
      if (body !== undefined) {
        const text = document.createElement('div');
        text.className = 'uat-part-text';
        text.appendChild(typeof body === 'string' ? uatRichText(body) : body);
        section.appendChild(text);
      }
      return section;
    }

    // The User's own decisions, as the board offers them: Accept and Send to Director.
    async function uatDecisions(ticket) {
      if (!state.workflow) {
        // A legacy board: the User's sign-off, and the reopen that hands the ticket to the Director.
        return {
          accept: { operation: 'user_sign_off', label: 'Accept', mode: 'direct', fields: [],
                    question: 'Accept this ticket?',
                    next: 'It goes to the Director, who completes it.' },
          send: { operation: 'user_reopen', label: 'Send to Director', mode: 'direct',
                  fields: [{ name: 'text', kind: 'text', label: 'Your message', required: true }],
                  question: 'Send this ticket and your message to the Director?',
                  next: 'It goes back to the Director, who reviews your message and decides what happens next.' },
        };
      }
      const described = await describeBoardUiActions(ticket.id);
      const mine = (described.operations || []).filter((op) => op.placement === 'uat_panel');
      return {
        accept: mine.find((op) => op.uat_decision === 'accept') || null,
        send: mine.find((op) => op.uat_decision === 'send') || null,
      };
    }

    // ticket_board.ask_director's own limit on a question (SYRD-629).
    const UAT_QUESTION_MAX = 4000;

    // The last refusal of each ticket's panel, kept across the redraw that follows it (SYRD-838).
    const uatRefusals = new Map();

    const UAT_ASK = { operation: 'ask_director', label: 'Ask Director', mode: 'direct',
                      fields: [{ name: 'question', kind: 'text', label: 'Your question', required: true }],
                      question: 'Send your question to the Director?',
                      next: 'The ticket stays in User Review. The Director answers here, beside your question.' };

    function uatButton(label, className, onClick) {
      const button = document.createElement('button');
      button.type = 'button';
      button.className = className;
      button.textContent = label;
      button.addEventListener('click', async () => {
        try {
          await onClick();
        } catch (failure) {
          // performBoardUiAction has said why, or the User cancelled.
        }
      });
      return button;
    }

    // The panel, or null for a ticket that is not the User's to review or decide now. The message box is one of
    // the detail's draft fields, so a redraw while the User is typing keeps what they wrote.
    function renderUatPanel(ticket, draftFields = null) {
      const reviewing = ticketIsUserReview(ticket) && !ticket.user_signoff;
      const withDirector = ticket.state === 'user_feedback';
      if (ticketIsUserReview(ticket) && ticket.user_signoff) {
        // Accepted, and not yet moved on: nothing more to do.
        const done = document.createElement('section');
        done.className = 'uat-panel uat-panel-accepted';
        done.setAttribute('data-uat-panel', ticket.id);
        done.setAttribute('data-uat-state', 'accepted');
        done.appendChild(uatSection('uat-note', 'UAT: Accepted ✓', 'The Director completes it next.'));
        return done;
      }
      if (!reviewing && !withDirector) {
        return null;
      }
      const panel = document.createElement('section');
      panel.className = 'uat-panel';
      panel.setAttribute('data-uat-panel', ticket.id);
      const heading = document.createElement('h2');
      heading.className = 'uat-title';
      heading.textContent = withDirector ? 'UAT: The Director is reviewing your message' : 'UAT: What you need to do';
      panel.appendChild(heading);
      if (withDirector) {
        const yours = (ticket.comments || []).filter((comment) => comment.who === 'user').pop();
        if (yours) {
          panel.appendChild(uatSection('uat-message', `Your message (${yours.ts || ''})`, yours.text || ''));
        }
        panel.appendChild(uatSection('uat-note', '', 'Nothing goes back to the implementer unless the Director sends '
          + 'it. The Director will return it to you, send it on, or tell you here what happens next.'));
        return panel;
      }
      const instructions = ticket.uat && ticket.uat.instructions;
      if (instructions && instructions.current) {
        panel.setAttribute('data-uat-state', 'instructions');
        [['do_this', 'Do this'], ['you_should_see', 'You should see'], ['then_choose', 'Then choose']]
          .forEach(([key, label]) => {
            const part = uatSection('uat-part', label, instructions[key]);
            part.setAttribute('data-uat-part', key);
            panel.appendChild(part);
          });
        const meta = document.createElement('div');
        meta.className = 'uat-meta';
        meta.setAttribute('data-uat-meta', '');
        meta.textContent = `Prepared by ${roleLabel(instructions.prepared_by)} · last updated ${instructions.prepared_at}`;
        panel.appendChild(meta);
      } else if (uatLegacyRequest(ticket)) {
        const request = uatLegacyRequest(ticket);
        panel.setAttribute('data-uat-state', 'legacy');
        panel.appendChild(uatSection('uat-part', `The Director's UAT request (${request.ts || ''})`, request.text || ''));
        const meta = document.createElement('div');
        meta.className = 'uat-meta';
        meta.textContent = 'From the ticket\'s comments: these steps were not prepared in the three-part form.';
        panel.appendChild(meta);
      } else {
        panel.setAttribute('data-uat-state', 'missing');
        panel.appendChild(uatSection('uat-missing', 'Director must prepare UAT steps',
          'There is nothing to try yet. Ask the Director below, or wait for the steps to appear here.'));
      }
      const thread = uatLatestQuestion(ticket);
      if (thread) {
        const exchange = uatSection('uat-thread', `Your question (${thread.question.asked_at})`, thread.question.question);
        exchange.setAttribute('data-uat-thread', '');
        if (thread.replies.length) {
          thread.replies.forEach((reply) => exchange.appendChild(
            uatSection('uat-reply', `Director (${reply.ts || ''})`, reply.text || '')));
        } else {
          exchange.appendChild(uatSection('uat-reply-pending', '', 'Waiting for the Director\'s answer.'));
        }
        panel.appendChild(exchange);
      }
      const label = document.createElement('label');
      label.className = 'uat-message-label';
      label.textContent = 'Questions or observations';
      const message = document.createElement('textarea');
      message.className = 'uat-message-input';
      message.setAttribute('data-uat-message', '');
      message.placeholder = 'Ask a question, say what you saw, or leave a note for the Director with Accept.';
      if (draftFields) {
        bindDetailDraftField(draftFields, message, 'uatMessage', '');
      }
      label.appendChild(message);
      panel.appendChild(label);
      // A question longer than the board takes says so as it is typed or pasted, before anything is sent.
      const limit = document.createElement('div');
      limit.className = 'uat-limit';
      limit.setAttribute('data-uat-limit', '');
      limit.setAttribute('aria-live', 'polite');
      const text = () => message.value.trim();
      const measure = () => {
        const length = text().length;
        limit.hidden = length <= UAT_QUESTION_MAX;
        limit.textContent = limit.hidden ? '' : `This is ${length.toLocaleString('en-US')} characters. Ask Director `
          + `takes ${UAT_QUESTION_MAX.toLocaleString('en-US')} at most; Accept and Send to Director take all of it.`;
      };
      message.addEventListener('input', measure);
      panel.appendChild(limit);
      // Why the last decision was refused: nothing happened, and what was typed is still in the box.
      const refusal = document.createElement('div');
      refusal.className = 'uat-refusal';
      refusal.setAttribute('data-uat-refusal', '');
      refusal.setAttribute('role', 'alert');
      // Said as the panel names the decision, and without the database's trace of where it failed.
      const refused = (label, failure) => {
        const why = `${label} refused: ${String(failure).split(/\s+CONTEXT:/)[0]}`;
        uatRefusals.set(ticket.id, why);
        refusal.textContent = why;
        refusal.hidden = false;
      };
      refusal.textContent = uatRefusals.get(ticket.id) || '';
      refusal.hidden = !refusal.textContent;
      panel.appendChild(refusal);
      const actions = document.createElement('div');
      actions.className = 'uat-actions';
      actions.setAttribute('data-uat-actions', '');
      const presets = (name) => (text() ? { [name]: text() } : {});
      // Done: the message was sent, so the box is empty again.
      const sent = async (label, op, values) => {
        await performBoardUiAction(ticket, op, values, {
          refused: (failure) => refused(label, failure),
          done: () => {
            uatRefusals.delete(ticket.id);
            refusal.hidden = true;
          },
        });
        markDetailDraftFieldsSaved(ticket.id, { uatMessage: '' });
      };
      // Accept with a note: the note is the acceptance's own text, so it is posted as the User's comment by the same
      // write, or nothing is (SYRD-838). An action that already asks for text is given the note as that text.
      const accepting = (accept) => {
        const note = text();
        if (!note) {
          return sent('Accept', accept, {});
        }
        const fields = accept.fields || [];
        return sent('Accept', {
          ...accept,
          question: `${accept.question || 'Accept this ticket?'} Your note will be posted as a comment for the Director.`,
          fields: fields.some((field) => field.name === 'text') ? fields
            : [...fields, { name: 'text', kind: 'fixed', label: 'Your note', value: note }],
        }, { text: note });
      };
      // Send to Director always carries what is in the box (or asks for a message if the box is empty),
      // even when the workflow transition itself does not require a reason (SYRD-1023).
      const sending = (send) => {
        const fields = send.fields || [];
        const field = fields.find((candidate) => candidate.kind !== 'fixed');
        if (field) {
          return sent('Send to Director', send, presets(field.name));
        }
        return sent('Send to Director', {
          ...send,
          fields: [...fields, { name: 'text', kind: 'text', label: 'Your message', required: true }],
        }, presets('text'));
      };
      actions.appendChild(uatButton('Ask Director', 'uat-ask', async () => {
        if (limit.hidden) {
          await sent('Ask Director', UAT_ASK, presets('question'));
        }
      }));
      panel.appendChild(actions);
      // A draft restored after a redraw is measured too, once it is in the box.
      queueMicrotask(measure);
      uatDecisions(ticket).then(({ accept, send }) => {
        if (accept) {
          const button = uatButton('Accept', 'primary uat-accept', () => accepting(accept));
          button.setAttribute('data-uat-decision', 'accept');
          actions.appendChild(button);
        }
        if (send) {
          const button = uatButton('Send to Director', 'uat-send', () => sending(send));
          button.setAttribute('data-uat-decision', 'send');
          actions.appendChild(button);
        }
      }).catch((failure) => {
        const note = document.createElement('div');
        note.className = 'soft-note';
        note.textContent = `Accept and Send to Director are unavailable: ${failure.message}`;
        actions.appendChild(note);
      });
      return panel;
    }
"""

STYLE_UAT = """
    .uat-panel { border: 2px solid rgba(125, 211, 252, 0.6); border-radius: 8px; padding: 12px 14px; margin: 0 0 12px;
                 background: linear-gradient(180deg, rgba(125, 211, 252, 0.18), rgba(125, 211, 252, 0.08));
                 color: var(--text); }
    .uat-panel-accepted { border-color: rgba(134, 239, 172, 0.5);
                          background: linear-gradient(180deg, rgba(134, 239, 172, 0.18), rgba(134, 239, 172, 0.08)); }
    .uat-title { font-size: 1.1rem; margin: 0 0 8px; }
    .uat-part { margin: 0 0 8px; }
    .uat-part-label { color: var(--accent); font-weight: 700; font-size: 0.85rem; text-transform: uppercase; letter-spacing: 0.03em; }
    .uat-part-text { white-space: pre-wrap; overflow-wrap: anywhere; }
    .uat-part-text code { font-family: ui-monospace, monospace; background: rgba(255, 255, 255, 0.1); padding: 0 3px;
                          border-radius: 3px; user-select: all; }
    .uat-part-text a { color: var(--accent); text-decoration: underline; }
    .uat-code-block { position: relative; margin: 4px 0; }
    .uat-code-block pre { margin: 0; padding: 6px 8px; background: rgba(255, 255, 255, 0.08); border-radius: 6px;
                          overflow-x: auto; }
    .uat-copy { position: absolute; top: 4px; right: 4px; font-size: 0.75rem; }
    .uat-meta, .uat-reply-pending { font-size: 0.8rem; opacity: 0.8; margin: 0 0 8px; }
    .uat-missing { font-weight: 600; }
    .uat-thread { border-left: 3px solid var(--accent); padding-left: 8px; margin: 0 0 8px; }
    .uat-reply { margin: 6px 0 0; }
    .uat-message-label { display: block; font-weight: 600; margin: 4px 0; }
    .uat-message-input { display: block; width: 100%; min-height: 3.2em; max-height: 50vh; box-sizing: border-box; }
    .uat-message > .uat-part-text, .uat-thread .uat-part-text { max-height: 40vh; overflow-y: auto; }
    .uat-limit { color: var(--warn); font-size: 0.85rem; margin: 4px 0; }
    .uat-refusal { color: var(--warn); font-weight: 600; margin: 4px 0; overflow-wrap: anywhere; }
    .uat-actions { display: flex; gap: 8px; flex-wrap: wrap; margin-top: 6px; }
    .board-ui-next { margin: 6px 0; font-weight: 600; }
"""
