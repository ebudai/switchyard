"""Board frontend API, event, and boot JavaScript."""

SCRIPT_APP = """    function ticketBoardWriteToken() {
      return String(window.TICKET_BOARD_WRITE_TOKEN ?? window.PGU_TICKET_BOARD_WRITE_TOKEN ?? '');
    }

    function setTicketBoardWriteToken(value) {
      const token = String(value ?? '');
      window.TICKET_BOARD_WRITE_TOKEN = token;
      window.PGU_TICKET_BOARD_WRITE_TOKEN = token;
    }

    function uploadSetQuery(setOptions = {}) {
      const params = new URLSearchParams();
      const setKind = String(setOptions.set || '').trim();
      const label = String(setOptions.label || '').trim();
      const attempt = String(setOptions.attempt || '').trim();
      if (setKind) {
        params.set('set', setKind);
      }
      if (label) {
        params.set('label', label);
      }
      if (attempt) {
        params.set('attempt', attempt);
      }
      if (setOptions.filename) {
        params.set('filename', String(setOptions.filename));
      }
      const query = params.toString();
      return query ? `?${query}` : '';
    }

    async function uploadImageBlob(blob, setOptions = {}) {
      const headers = { 'Content-Type': blob.type || 'image/png' };
      const writeToken = ticketBoardWriteToken();
      if (writeToken) {
        headers['X-Ticket-Board-Write-Token'] = writeToken;
      }
      const response = await fetch(`/api/upload${uploadSetQuery(setOptions)}`, {
        method: 'POST',
        headers,
        body: blob,
      });
      if (!response.ok) {
        throw new Error(await response.text());
      }
      const payload = await response.json();
      return payload.image;
    }

    // SYRD-1293: the ticket page keeps these through a redraw, so a finished attach is what empties them.
    const BLANK_ATTACH_DRAFT = { attachSet: '', attachAttempt: '', attachLabel: '' };

    function readAttachmentSetOptions(root) {
      if (!root) {
        return {};
      }
      return {
        set: root.querySelector('[data-attach-set]')?.value || '',
        label: root.querySelector('[data-attach-label]')?.value || '',
        attempt: root.querySelector('[data-attach-attempt]')?.value || '',
      };
    }

    function readCreateAttachmentSetOptions() {
      return readAttachmentSetOptions(createAttachDropZone);
    }

    function imageFilesFromList(files) {
      return Array.from(files || []).filter((file) => String(file.type || '').startsWith('image/'));
    }

    async function attachImageFiles(files, context, setOptions = {}) {
      const imageFiles = imageFilesFromList(files);
      if (!imageFiles.length) {
        throw new Error('attach requires at least one image file');
      }
      const detailTicket = context === 'detail' ? selectedTicket() : null;
      if (context === 'detail' && !detailTicket) {
        throw new Error('no ticket selected for image attach');
      }
      const label = imageFiles.length === 1 ? 'image' : `${imageFiles.length} images`;
      setCreateStatus(`Uploading ${label}…`);
      const uploaded = [];
      for (const imageFile of imageFiles) {
        uploaded.push(await uploadImageBlob(imageFile, { ...setOptions, filename: imageFile.name || '' }));
      }
      const uploadedPaths = uploaded.map((item) => item.path);
      await requestBoardReload();
      if (context === 'detail') {
        const ticket = selectedTicket();
        if (!ticket || ticket.id !== detailTicket.id) {
          throw new Error('selected ticket changed during image attach');
        }
        setCreateStatus(`Attached ${label} to ${ticket.id}.`);
        await updateTicket(ticket.id, {
          screenshots: uniquePaths([...ticketScreenshotPaths(ticket), ...uploadedPaths]),
        }, 'user');
        markDetailDraftFieldsSaved(ticket.id, BLANK_ATTACH_DRAFT);
        setCreateStatus(`Attached ${label} to ${ticket.id}.`);
        return;
      }
      state.pendingCreateScreenshots = uniquePaths([...state.pendingCreateScreenshots, ...uploadedPaths]);
      renderCreatePreview();
      setCreateStatus(`Attached ${label} to the new ticket.`);
    }

    function wireImageDropZone(dropZone, context, getSetOptions = () => ({})) {
      if (!dropZone) {
        return;
      }
      const reset = () => dropZone.classList.remove('drag-active');
      dropZone.addEventListener('dragover', (event) => {
        const items = Array.from(event.dataTransfer?.items || []);
        const hasImage = items.some((item) => String(item.type || '').startsWith('image/'))
          || imageFilesFromList(event.dataTransfer?.files || []).length > 0;
        if (!hasImage) {
          return;
        }
        event.preventDefault();
        dropZone.classList.add('drag-active');
      });
      dropZone.addEventListener('dragleave', (event) => {
        if (!dropZone.contains(event.relatedTarget)) {
          reset();
        }
      });
      dropZone.addEventListener('drop', async (event) => {
        const files = imageFilesFromList(event.dataTransfer?.files || []);
        if (!files.length) {
          reset();
          return;
        }
        event.preventDefault();
        reset();
        try {
          await attachImageFiles(files, context, getSetOptions());
        } catch (error) {
          setCreateStatus(error.message, true);
          await requestBoardReload();
        }
      });
    }

    async function attachPastedImage(image, context) {
      const label = context === 'detail' ? 'Attaching pasted screenshot…' : 'Uploading pasted screenshot…';
      setCreateStatus(label);
      const uploaded = await uploadImageBlob(
        image,
        context === 'detail' ? readAttachmentSetOptions(detailContentEl) : readCreateAttachmentSetOptions(),
      );
      await requestBoardReload();
      if (context === 'detail') {
        const ticket = selectedTicket();
        if (!ticket) {
          throw new Error('no ticket selected for screenshot attach');
        }
        await updateTicket(ticket.id, {
          screenshots: uniquePaths([...ticketScreenshotPaths(ticket), uploaded.path]),
        }, 'user');
        markDetailDraftFieldsSaved(ticket.id, BLANK_ATTACH_DRAFT);
        setCreateStatus(`Attached pasted image to ${ticket.id}.`);
        return;
      }
      state.pendingCreateScreenshots = uniquePaths([...state.pendingCreateScreenshots, uploaded.path]);
      renderCreatePreview();
      setCreateStatus('Pasted image attached to the new ticket.');
    }

    function toggleControl(labelText, checked, onChange, options = {}) {
      const label = document.createElement('label');
      label.className = 'check';
      const input = document.createElement('input');
      input.type = 'checkbox';
      input.checked = checked;
      input.disabled = !!options.disabled;
      if (options.title) {
        label.title = options.title;
      }
      input.addEventListener('change', async () => {
        const nextChecked = input.checked;
        const previousChecked = !nextChecked;
        try {
          await onChange(nextChecked);
        } catch (error) {
          input.checked = previousChecked;
          setCreateStatus(error.message, true);
          await requestBoardReload();
        }
      });
      label.append(input, document.createTextNode(labelText));
      return label;
    }

    async function loadBoard() {
      const loadSequence = state.loadSequence + 1;
      state.loadSequence = loadSequence;
      const response = await fetch('/api/board', { cache: 'no-store' });
      if (!response.ok) {
        throw new Error(await response.text());
      }
      const payload = await response.json();
      if (loadSequence !== state.loadSequence) {
        return;
      }
      // What is open is redrawn below: keep what was typed into it, including while this load was in flight
      // (SYRD-629: a message typed into the UAT panel during a refresh was lost).
      rememberDetailDraft();
      updateRefreshRequired(payload.build_id);
      state.tickets = payload.tickets;
      state.screenshots = payload.screenshots;
      state.errors = payload.errors;
      state.states = payload.states || [];
      state.columns = normalizeBoardColumns(payload.columns || [], state.states);
      state.assignees = payload.assignees;
      state.callerRoles = payload.caller_roles || [];
      state.workflow = payload.workflow || null;
      // SYRD-714: a phone notification links one ticket of this board (#ticket=PREFIX-N); it opens once, on arrival.
      const linked = state.linkOpened ? null : /^#ticket=([A-Z][A-Z0-9]*-[0-9]+)$/.exec(window.location.hash);
      state.linkOpened = true;
      if (linked && state.tickets.some((ticket) => ticket.id === linked[1])) { state.selectedId = linked[1]; state.detailOpen = true; }
      if (state.selectedId &&!state.tickets.some((ticket) => ticket.id === state.selectedId)) {
        clearDetailDraft();
        state.selectedId = null;
        state.detailOpen = false;
        state.lightboxEntry = null;
      }
      storePathEl.textContent = payload.store_path;
      framePathEl.textContent = payload.frame_dir;
      refreshLineEl.textContent = formatWhen(payload.refreshed_at);
      populateCreateForm();
      renderCreateSection();
      renderErrors();
      renderStateVisibilityToggles();
      renderBoard();
      renderDetail();
      syncImageLightbox();
      restoreScrollPositionAfterRefresh();
    }

    async function requestBoardReload() {
      if (state.loadInFlight) {
        state.loadQueued = true;
        return state.loadInFlight;
      }
      state.loadInFlight = (async () => {
        try {
          await loadBoard();
        } finally {
          state.loadInFlight = null;
          if (state.loadQueued) {
            state.loadQueued = false;
            void requestBoardReload();
          }
        }
      })();
      return state.loadInFlight;
    }

    function renderErrors() {
      if (!state.errors.length) {
        errorBoxEl.hidden = true;
        errorBoxEl.textContent = '';
        return;
      }
      errorBoxEl.hidden = false;
      errorBoxEl.textContent = '';
      const heading = document.createElement('strong');
      heading.textContent = 'Store read errors';
      errorBoxEl.appendChild(heading);
      state.errors.forEach((item) => {
        errorBoxEl.appendChild(document.createElement('br'));
        errorBoxEl.appendChild(document.createTextNode(`${item.file}: ${item.error}`));
      });
    }

    async function createTicket() {
      const payload = {
        title: titleInput.value,
        body: bodyInput.value,
        initial_state: createDraftInput.checked ? 'draft' : (createBacklogInput.checked ? 'backlog' : undefined),  // SYRD-941: none, the board's default
        screenshot: state.pendingCreateScreenshots[0] || null,
        screenshots: state.pendingCreateScreenshots,
        needs_user_signoff: needsUserInput.checked,
        regression: createRegressionInput.checked,
      };
      // A draft takes no assignee: the board places it (SYRD-521).
      if (!createDraftInput.checked) {
        payload.assignee = assigneeInput.value;
      }
      const result = await postTicketAction('/api/tickets/actions/create_ticket', payload, 'user');
      titleInput.value = '';
      bodyInput.value = '';
      createDraftInput.checked = false;
      createBacklogInput.checked = false;
      needsUserInput.checked = false;
      createRegressionInput.checked = false;
      state.pendingCreateScreenshots = [];
      renderCreatePreview();
      setCreateStatus(`Created ${result.ticket.id}.`);
      await requestBoardReload();
    }

    // SYRD-598: the board page acts as the User, whatever a caller passes. A
    // Director operation is the User's, confirmed, carrying the single-use grant
    // the server issued for exactly it.
    function ticketWriteHeaders(_callerRole = null, delegation = '') {
      const headers = { 'Content-Type': 'application/json', 'X-Ticket-Board-Caller-Role': 'user' };
      const writeToken = ticketBoardWriteToken();
      if (writeToken) {
        headers['X-Ticket-Board-Write-Token'] = writeToken;
      }
      if (delegation) {
        headers['X-Ticket-Board-UI-Delegation'] = delegation;
      }
      return headers;
    }

    function pendingWriteStorageKey() {
      return `${BOARD_STORAGE_NAMESPACE}:pending-write`;
    }

    function legacyPendingWriteStorageKey() {
      return `${LEGACY_PGU_STORAGE_NAMESPACE}:pending-write`;
    }

    function pendingWriteMetadata(path) {
      const match = /^\\/api\\/tickets\\/([^/]+)\\/actions\\/([^/]+)$/.exec(path);
      if (!match) {
        return { ticketId: '', operation: '' };
      }
      return {
        ticketId: decodeURIComponent(match[1] || '').toUpperCase(),
        operation: decodeURIComponent(match[2] || ''),
      };
    }

    function storePendingWriteForRefresh(path, payload, callerRole) {
      const metadata = pendingWriteMetadata(path);
      try {
        window.localStorage.setItem(pendingWriteStorageKey(), JSON.stringify({
          path,
          payload: payload || {},
          callerRole,
          ticketId: metadata.ticketId,
          operation: metadata.operation,
          project: BOARD_IDENTITY.project,
          ticketPrefix: BOARD_IDENTITY.ticketPrefix,
        }));
      } catch (error) {
        throw new Error('A newer board version is deployed; refresh before submitting.');
      }
    }

    function clearPendingWriteForRefresh() {
      try {
        window.localStorage.removeItem(pendingWriteStorageKey());
        if (IS_LEGACY_PGU_BOARD) {
          window.localStorage.removeItem(legacyPendingWriteStorageKey());
        }
      } catch (error) {
        // localStorage can be unavailable in private or locked-down browsers.
      }
    }

    function readPendingWriteForRefresh() {
      try {
        const key = pendingWriteStorageKey();
        let raw = window.localStorage.getItem(key) || '';
        let fromLegacyKey = false;
        if (!raw && IS_LEGACY_PGU_BOARD) {
          raw = window.localStorage.getItem(legacyPendingWriteStorageKey()) || '';
          fromLegacyKey = !!raw;
        }
        if (!raw) {
          return null;
        }
        const pending = JSON.parse(raw);
        const identityMatches = fromLegacyKey
          ? IS_LEGACY_PGU_BOARD
          : pending.project === BOARD_IDENTITY.project && pending.ticketPrefix === BOARD_IDENTITY.ticketPrefix;
        if (!identityMatches) {
          return null;
        }
        if (fromLegacyKey) {
          pending.project = BOARD_IDENTITY.project;
          pending.ticketPrefix = BOARD_IDENTITY.ticketPrefix;
          window.localStorage.setItem(key, JSON.stringify(pending));
          window.localStorage.removeItem(legacyPendingWriteStorageKey());
        }
        return pending;
      } catch (error) {
        return null;
      }
    }

    async function refreshClientConfig() {
      const previousToken = ticketBoardWriteToken();
      const response = await fetch('/api/client-config', { cache: 'no-store' });
      if (!response.ok) {
        throw new Error(await response.text());
      }
      const payload = await response.json();
      const nextToken = String(payload.write_token || '');
      if (nextToken) {
        setTicketBoardWriteToken(nextToken);
      }
      updateRefreshRequired(payload.build_id);
      return {
        tokenChanged: !!nextToken && nextToken !== previousToken,
        buildChanged: state.refreshRequired,
      };
    }

    function reloadAndReplayWrite(path, payload, callerRole) {
      storePendingWriteForRefresh(path, payload, callerRole);
      performSmartRefresh();
      return new Promise(() => {});
    }

    function isStaleWriteTokenError(status, text) {
      return status === 403 || (/write[- ]token/i.test(text || '') && /(invalid|missing)/i.test(text || ''));
    }

    // SYRD-669: every write the page sends, its board UI requests included, as the User with the board's write
    // token. A board restarted since the page loaded has a new token: refused for the old one, the page asks
    // /api/client-config once and, if the page's token is then another than the refused request carried -- its own
    // refresh or another request's brought it (SYRD-1144) -- sends the request once more. `delegation`, given, is
    // a function that mints the confirmation the request carries -- again for the second try, since one minted
    // by the old process is bound to a session the new one never issued.
    async function sendBoardWrite(path, payload, options = {}) {
      let sentWith = '';
      const send = async () => {
        const headers = ticketWriteHeaders('user', options.delegation ? await options.delegation() : '');
        sentWith = headers['X-Ticket-Board-Write-Token'] || '';
        return fetch(path, { method: 'POST', headers, credentials: 'same-origin', body: JSON.stringify(payload || {}) });
      };
      let response = await send();
      let text = await response.text();
      if (!response.ok && isStaleWriteTokenError(response.status, text)) {
        await refreshClientConfig();
        if (ticketBoardWriteToken() !== sentWith) {
          response = await send();
          text = await response.text();
        }
      }
      if (!response.ok) {
        const refused = new Error(text || `The board refused this (${response.status}).`);
        refused.boardRefused = true;
        throw refused;
      }
      return JSON.parse(text);
    }

    async function postTicketAction(path, payload, callerRole, options = {}) {
      if (!options.skipFreshCheck) {
        const config = await refreshClientConfig();
        if (config.buildChanged && !config.tokenChanged) {
          return reloadAndReplayWrite(path, payload, callerRole);
        }
      }
      try {
        return await sendBoardWrite(path, payload, options);
      } catch (failure) {
        if (failure.boardRefused && state.refreshRequired && !options.skipReloadReplay) {
          return reloadAndReplayWrite(path, payload, callerRole);
        }
        throw failure;
      }
    }

    async function replayPendingWriteAfterRefresh() {
      const pending = readPendingWriteForRefresh();
      if (!pending || !pending.path) {
        return;
      }
      clearPendingWriteForRefresh();
      const result = await postTicketAction(
        pending.path,
        pending.payload || {},
        pending.callerRole || '',
        { skipFreshCheck: true, skipReloadReplay: true },
      );
      if (pending.operation === 'add_comment' && pending.ticketId) {
        clearPersistentCommentDraft(pending.ticketId);
        setCreateStatus(`Comment added to ${pending.ticketId}.`);
      } else {
        setCreateStatus('Submitted after refreshing to the newer board version.');
      }
      await requestBoardReload();
      return result;
    }

    function ticketForWrite(ticketId) {
      return state.tickets.find((ticket) => ticket.id === ticketId) || null;
    }

    function actionReason(patch) {
      if (patch.comment && patch.comment.text) {
        return patch.comment.text;
      }
      return patch.reason || patch.text || '';
    }

    function metadataPatch(patch) {
      const allowed = new Set([
        'title',
        'body',
        'parent_id',
        'screenshots',
        'screenshot',
        'implementation',
        'audit_prompt',
        'needs_inspection',
        'needs_audit',
        'needs_user_signoff',
        'commit_exempt',
        'regression',
        'audit_signoff',
        'inspector_signoff',
        'user_signoff',
      ]);
      const metadata = {};
      Object.entries(patch).forEach(([key, value]) => {
        if (allowed.has(key)) {
          metadata[key] = value;
        }
      });
      return metadata;
    }

    function savedDraftFieldsForPatch(patch, consumed) {
      const fieldKeys = {
        title: 'title',
        parent_id: 'parentId',
        blocked_reason: 'blockedReason',
        implementation: 'implementation',
        audit_prompt: 'auditPrompt',
        commit_hash: 'commitHash',
      };
      const savedFields = {};
      Object.entries(fieldKeys).forEach(([patchKey, draftKey]) => {
        if (Object.prototype.hasOwnProperty.call(patch, patchKey) && consumed.has(patchKey)) {
          savedFields[draftKey] = patch[patchKey];
        }
      });
      return savedFields;
    }

    async function updateTicketAction(ticketId, operation, payload, callerRole) {
      return postTicketAction(
        `/api/tickets/${encodeURIComponent(ticketId)}/actions/${encodeURIComponent(operation)}`,
        payload,
        callerRole,
      );
    }

    async function updateTicket(ticketId, patch, callerRole = null) {
      const normalizedCaller = callerRole ? callerRole.trim().toLowerCase() : '';
      if (!normalizedCaller) {
        throw new Error('ticket write requires a caller role');
      }
      const ticket = ticketForWrite(ticketId);
      const previousState = ticket ? ticket.state : '';
      const consumed = new Set();
      let consumedComment = false;

      // SYRD-598: a Director edit or a publication decision is not a field edit the page makes;
      // a publication is resolved through the confirmed board-UI action the server describes.
      if (Object.prototype.hasOwnProperty.call(patch, 'state')) {
        const nextState = String(patch.state || '').trim().toLowerCase();
        if (nextState === 'in_progress' && patch.comment && previousState === 'inspection') {
          const payload = { recommendations: actionReason(patch) };
          if (Object.prototype.hasOwnProperty.call(patch, 'assignee')) {
            payload.target_assignee = patch.assignee;
          }
          await updateTicketAction(ticketId, 'inspector_kick_back', payload, normalizedCaller);
          consumed.add('assignee');
          consumedComment = true;
        } else if (nextState === 'in_progress' && patch.comment && previousState === 'audit') {
          const payload = { reason: actionReason(patch) };
          if (Object.prototype.hasOwnProperty.call(patch, 'assignee')) {
            payload.target_assignee = patch.assignee;
          }
          await updateTicketAction(ticketId, 'audit_kick_back', payload, normalizedCaller);
          consumed.add('assignee');
          consumedComment = true;
        } else if (nextState === 'in_progress' && Object.prototype.hasOwnProperty.call(patch, 'assignee')) {
          await updateTicketAction(
            ticketId,
            'route',
            { state: nextState, assignee: patch.assignee },
            normalizedCaller,
          );
          consumed.add('assignee');
        } else if (nextState === 'in_progress') {
          await updateTicketAction(ticketId, 'start_work', {}, normalizedCaller);
        } else if (nextState === 'inspection') {
          await updateTicketAction(
            ticketId,
            'submit_to_audit',
            { commit_hash: patch.commit_hash || ticket?.commit_hash || '' },
            normalizedCaller,
          );
          consumed.add('commit_hash');
        } else if (nextState === 'audit') {
          if (previousState === 'inspection') {
            await updateTicketAction(ticketId, 'inspector_sign_off', {}, normalizedCaller);
            consumed.add('inspector_signoff');
          } else {
            await updateTicketAction(
              ticketId,
              'submit_to_audit',
              { commit_hash: patch.commit_hash || ticket?.commit_hash || '' },
              normalizedCaller,
            );
            consumed.add('commit_hash');
          }
        } else if (nextState === 'done') {
          await updateTicketAction(
            ticketId,
            'mark_done',
            { commit_hash: patch.commit_hash || ticket?.commit_hash || '' },
            normalizedCaller,
          );
          consumed.add('commit_hash');
        } else if (nextState === 'backlog') {
          await updateTicketAction(ticketId, 'defer', {}, normalizedCaller);
        } else if (nextState === 'cancelled') {
          await updateTicketAction(ticketId, 'cancel', { reason: actionReason(patch) }, normalizedCaller);
          consumedComment = true;
        } else if (nextState === 'analysis' && previousState === 'draft') {
          await updateTicketAction(ticketId, 'release_draft', {}, normalizedCaller);
        } else if (
          nextState === 'analysis' &&
          ['user_review', 'director_review', 'done'].includes(previousState)
        ) {
          await updateTicketAction(ticketId, 'user_reopen', { reason: actionReason(patch) }, normalizedCaller);
          consumedComment = true;
        } else if (nextState === 'analysis' && previousState === 'in_progress' && normalizedCaller !== 'director') {
          await updateTicketAction(ticketId, 'implementer_kick_back', { reason: actionReason(patch) }, normalizedCaller);
          consumedComment = true;
        } else if (['dat', 'director_review', 'user_review'].includes(nextState) && previousState === 'audit') {
          await updateTicketAction(ticketId, 'audit_sign_off', { text: actionReason(patch) }, normalizedCaller);
          consumed.add('audit_signoff');
          consumedComment = true;
        } else if (nextState === 'director_review' && previousState === 'in_progress') {
          await updateTicketAction(
            ticketId,
            'submit_to_audit',
            { commit_hash: patch.commit_hash || ticket?.commit_hash || '' },
            normalizedCaller,
          );
          consumed.add('commit_hash');
        } else if (nextState === 'user_review' && previousState === 'dat') {
          await updateTicketAction(ticketId, 'director_dat_sign_off', { text: actionReason(patch) }, normalizedCaller);
          consumedComment = !!actionReason(patch);
        } else if (nextState === 'in_progress' && previousState === 'dat') {
          await updateTicketAction(
            ticketId,
            'director_dat_kick_back',
            { reason: actionReason(patch), target_assignee: patch.assignee || ticket?.assignee || '' },
            normalizedCaller,
          );
          consumed.add('assignee');
          consumedComment = true;
        } else if (nextState === 'director_review' && previousState === 'user_review') {
          await updateTicketAction(ticketId, 'user_sign_off', { text: actionReason(patch) }, normalizedCaller);
          consumed.add('user_signoff');
          consumedComment = !!actionReason(patch);
        } else {
          await updateTicketAction(
            ticketId,
            'route',
            { state: nextState, assignee: patch.assignee || ticket?.assignee || '' },
            normalizedCaller,
          );
          consumed.add('assignee');
        }
        consumed.add('state');
      } else if (Object.prototype.hasOwnProperty.call(patch, 'assignee')) {
        // An owner change with no stage change is not a transition, and route
        // has no same-stage form to borrow. The reason travels with it and is
        // recorded as the attributed comment, so it is not also posted here.
        await updateTicketAction(
          ticketId,
          'reassign',
          { assignee: patch.assignee, reason: actionReason(patch) },
          normalizedCaller,
        );
        consumed.add('assignee');
        consumedComment = true;
      }

      if (Object.prototype.hasOwnProperty.call(patch, 'blocked_by') || Object.prototype.hasOwnProperty.call(patch, 'blocked_reason')) {
        await updateTicketAction(
          ticketId,
          'set_blockers',
          {
            blocked_by: patch.blocked_by || ticket?.blocked_by || [],
            blocked_reason: Object.prototype.hasOwnProperty.call(patch, 'blocked_reason') ? patch.blocked_reason : ticket?.blocked_reason || '',
          },
          normalizedCaller,
        );
        consumed.add('blocked_by');
        consumed.add('blocked_reason');
      }

      if (Object.prototype.hasOwnProperty.call(patch, 'manually_controlled')) {
        await updateTicketAction(ticketId, 'set_manually_controlled', { manually_controlled: patch.manually_controlled }, normalizedCaller);
        consumed.add('manually_controlled');
      }

      if (patch.audit_signoff === true && !consumed.has('audit_signoff')) {
        await updateTicketAction(ticketId, 'audit_sign_off', { text: actionReason(patch) }, normalizedCaller);
        consumed.add('audit_signoff');
        consumedComment = true;
      }
      if (patch.inspector_signoff === true && !consumed.has('inspector_signoff')) {
        await updateTicketAction(ticketId, 'inspector_sign_off', {}, normalizedCaller);
        consumed.add('inspector_signoff');
      }
      if (patch.user_signoff === true && !consumed.has('user_signoff')) {
        await updateTicketAction(ticketId, 'user_sign_off', { text: actionReason(patch) }, normalizedCaller);
        consumed.add('user_signoff');
        consumedComment = !!actionReason(patch);
      }

      if (patch.comment && !consumedComment) {
        await updateTicketAction(ticketId, 'add_comment', { text: patch.comment.text || '', urgent: !!patch.comment.urgent }, normalizedCaller);
        consumed.add('comment');
      }

      const editable = metadataPatch(patch);
      consumed.forEach((key) => delete editable[key]);
      if (Object.keys(editable).length) {
        await updateTicketAction(ticketId, 'edit_fields', editable, normalizedCaller);
        Object.keys(editable).forEach((key) => consumed.add(key));
      }
      markDetailDraftFieldsSaved(ticketId, savedDraftFieldsForPatch(patch, consumed));
      await requestBoardReload();
    }

    async function submitComment(ticketId, who, text, nextState = null, urgent = false) {
      const trimmedWho = who.trim();
      const trimmedText = text.trim();
      if (!trimmedWho) {
        throw new Error('comment requires an author');
      }
      if (!trimmedText && !nextState) {
        throw new Error('comment requires non-empty text');
      }
      const patch = {};
      if (trimmedText) {
        patch.comment = {
          who: trimmedWho,
          text: trimmedText,
          urgent: !!urgent,
        };
      }
      if (nextState) {
        patch.state = nextState;
      }
      clearDetailDraft(ticketId);
      await updateTicket(ticketId, patch, trimmedWho);
      clearPersistentCommentDraft(ticketId);
      setCreateStatus(nextState ? `Moved ${ticketId} to ${stateLabel(nextState)}.` : `Comment added to ${ticketId}.`);
    }

    async function submitUserSignoff(ticketId, who, text) {
      const patch = { user_signoff: true };
      const trimmedWho = who.trim();
      const trimmedText = text.trim();
      if (trimmedWho && trimmedText) {
        patch.comment = {
          who: trimmedWho,
          text: trimmedText,
        };
      }
      clearDetailDraft(ticketId);
      await updateTicket(ticketId, patch, trimmedWho);
      clearPersistentCommentDraft(ticketId);
      setCreateStatus(`Signed off ✓ ${ticketId} moved to Final Sign-Off.`);
    }

    async function handleCreateSubmit() {
      try {
        await createTicket();
      } catch (error) {
        setCreateStatus(error.message, true);
      }
    }

    function submitCreateOnEnter(event) {
      if (event.key !== 'Enter' || event.shiftKey || event.ctrlKey || event.altKey || event.metaKey) {
        return;
      }
      event.preventDefault();
      void handleCreateSubmit();
    }

    createBtn.addEventListener('click', handleCreateSubmit);
    createAttachImageBtn.addEventListener('click', () => {
      createImageInput.click();
    });
    createImageInput.addEventListener('change', async () => {
      try {
        await attachImageFiles(createImageInput.files, 'create', readCreateAttachmentSetOptions());
      } catch (error) {
        setCreateStatus(error.message, true);
      } finally {
        createImageInput.value = '';
      }
    });
    wireImageDropZone(createAttachDropZone, 'create', readCreateAttachmentSetOptions);
    titleInput.addEventListener('keydown', submitCreateOnEnter);
    assigneeInput.addEventListener('keydown', submitCreateOnEnter);
    createDraftInput.addEventListener('keydown', submitCreateOnEnter);
    createBacklogInput.addEventListener('keydown', submitCreateOnEnter);
    createRegressionInput.addEventListener('keydown', submitCreateOnEnter);

    createSectionToggleEl.addEventListener('click', () => {
      toggleSection('new_ticket');
    });

    showDeferredInput.addEventListener('change', () => {
      state.showDeferred = showDeferredInput.checked;
      renderStateVisibilityToggles();
      renderBoard();
    });

    showDoneInput.addEventListener('change', () => {
      state.showDone = showDoneInput.checked;
      renderStateVisibilityToggles();
      renderBoard();
    });

    showCancelledInput.addEventListener('change', () => {
      state.showCancelled = showCancelledInput.checked;
      renderStateVisibilityToggles();
      renderBoard();
    });

    detailCloseBtn.addEventListener('click', () => {
      closeDetail();
    });

    detailOverlayEl.addEventListener('click', (event) => {
      if (event.target === detailOverlayEl) {
        closeDetail();
      }
    });

    imageLightboxCloseBtn.addEventListener('click', () => {
      closeImageLightbox();
    });

    imageLightboxOverlayEl.addEventListener('click', (event) => {
      if (event.target === imageLightboxOverlayEl) {
        closeImageLightbox();
      }
    });

    imageCropStartBtn.addEventListener('click', () => {
      startImageCrop();
    });

    imageCropCancelBtn.addEventListener('click', () => {
      cancelImageCrop();
    });

    imageCropConfirmBtn.addEventListener('click', async () => {
      try {
        await attachCurrentCrop();
      } catch (error) {
        setCreateStatus(error.message, true);
        await requestBoardReload();
      }
    });

    imageCropLayerEl.addEventListener('pointerdown', (event) => {
      if (!state.cropState) {
        return;
      }
      event.preventDefault();
      imageCropLayerEl.setPointerCapture(event.pointerId);
      const point = clampPointToDisplayedImage(event.clientX, event.clientY);
      state.cropState.dragging = true;
      state.cropState.start = point;
      state.cropState.box = null;
      syncCropControls();
    });

    imageCropLayerEl.addEventListener('pointermove', (event) => {
      if (!state.cropState?.dragging || !state.cropState.start) {
        return;
      }
      event.preventDefault();
      setCropBoxFromPoints(state.cropState.start, clampPointToDisplayedImage(event.clientX, event.clientY));
    });

    imageCropLayerEl.addEventListener('pointerup', (event) => {
      if (!state.cropState?.dragging || !state.cropState.start) {
        return;
      }
      event.preventDefault();
      setCropBoxFromPoints(state.cropState.start, clampPointToDisplayedImage(event.clientX, event.clientY));
      state.cropState.dragging = false;
      imageCropLayerEl.releasePointerCapture(event.pointerId);
    });

    document.addEventListener('keydown', (event) => {
      if (event.key !== 'Escape') {
        return;
      }
      if (state.cropState) {
        cancelImageCrop();
        return;
      }
      if (imageLightboxIsOpen()) {
        closeImageLightbox();
        return;
      }
      if (state.detailOpen) {
        closeDetail();
      }
    });

    const handleMobileSectionMediaChange = () => {
      renderCreateSection();
      renderBoard();
    };
    if (typeof mobileSectionMedia.addEventListener === 'function') {
      mobileSectionMedia.addEventListener('change', handleMobileSectionMediaChange);
    } else if (typeof mobileSectionMedia.addListener === 'function') {
      mobileSectionMedia.addListener(handleMobileSectionMediaChange);
    }

    document.addEventListener('paste', async (event) => {
      const items = Array.from(event.clipboardData?.items || []);
      const imageItem = items.find((item) => item.type.startsWith('image/'));
      if (!imageItem) {
        return;
      }
      const blob = imageItem.getAsFile();
      if (!blob) {
        return;
      }
      event.preventDefault();
      try {
        const activeElement = document.activeElement;
        const useDetail = !!(activeElement && detailContentEl.contains(activeElement) && selectedTicket());
        await attachPastedImage(blob, useDetail ? 'detail' : 'create');
      } catch (error) {
        setCreateStatus(error.message, true);
      }
    });

    ['keydown', 'input', 'pointerdown', 'touchstart'].forEach((eventName) => {
      document.addEventListener(eventName, markUserActivity, { capture: true, passive: true });
    });

    refreshUpdateButtonEl.addEventListener('click', () => {
      if (state.refreshRequired) {
        performSmartRefresh();
      }
    });

    const LIVE_UPDATE_FAILURE_LIMIT = 3;

    function setLiveUpdateWarning(reason) {
      if (state.liveUpdateWarning === reason) {
        return;
      }
      state.liveUpdateWarning = reason;
      if (!reason) {
        setCreateStatus('Live updates restored; the board is current again.');
        return;
      }
      setCreateStatus(`Live updates are not reaching this board (${reason}). Reload to see current state.`, true);
    }

    function connectEvents() {
      if (!window.EventSource) {
        setCreateStatus('EventSource unavailable; live updates disabled.', true);
        return;
      }
      if (state.eventReconnectTimer) {
        window.clearTimeout(state.eventReconnectTimer);
        state.eventReconnectTimer = null;
      }
      if (state.eventSource) {
        state.eventSource.close();
      }
      const eventSource = new EventSource('/events');
      state.eventSource = eventSource;
      eventSource.addEventListener('version', (event) => {
        try {
          const payload = JSON.parse(event.data || '{}');
          updateRefreshRequired(payload.build_id);
        } catch (error) {
          void requestBoardReload();
        }
      });
      eventSource.addEventListener('board', () => {
        state.eventFailures = 0;
        void requestBoardReload();
      });
      // The server says so when its reconciler stops working. A board that
      // looks current and is not is worse than one that says it might be.
      eventSource.addEventListener('sync', (event) => {
        try {
          const payload = JSON.parse(event.data || '{}');
          setLiveUpdateWarning(payload.degraded ? (payload.reason || 'the board service cannot read its own state') : '');
        } catch (error) {
          setLiveUpdateWarning('live update status could not be read');
        }
      });
      eventSource.onerror = () => {
        if (state.eventSource !== eventSource) {
          return;
        }
        eventSource.close();
        state.eventSource = null;
        state.eventFailures = (state.eventFailures || 0) + 1;
        if (state.eventFailures >= LIVE_UPDATE_FAILURE_LIMIT) {
          // Reconnecting quietly forever leaves a stale board looking healthy.
          setLiveUpdateWarning('lost the live connection to the board service');
        }
        state.eventReconnectTimer = window.setTimeout(() => {
          state.eventReconnectTimer = null;
          connectEvents();
        }, 1500);
      };
    }

    async function boot() {
      try {
        await requestBoardReload();
        const replayed = await replayPendingWriteAfterRefresh();
        if (!replayed) {
          setCreateStatus('Ready.');
        }
      } catch (error) {
        setCreateStatus(error.message, true);
      }
      connectEvents();
    }

    window.addEventListener('beforeunload', () => {
      if (state.eventReconnectTimer) {
        window.clearTimeout(state.eventReconnectTimer);
      }
      if (state.eventSource) {
        state.eventSource.close();
        state.eventSource = null;
      }
    });
    window.addEventListener('hashchange', () => { state.linkOpened = false; void requestBoardReload(); });  // SYRD-714

    boot();
"""
