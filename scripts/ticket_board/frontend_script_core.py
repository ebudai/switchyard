"""Core board frontend JavaScript helpers and board rendering."""

from __future__ import annotations

import json

from .frontend_script_attachments import SCRIPT_ATTACHMENTS
from .frontend_script_refresh import SCRIPT_REFRESH
from .frontend_script_ticket_links import SCRIPT_TICKET_LINKS
from .project_provision import WorkflowStageSeed, schema_workflow_stages


def default_state_labels(stages: tuple[WorkflowStageSeed, ...] | None = None) -> dict[str, str]:
    return {stage.name: stage.display_label for stage in (stages if stages is not None else schema_workflow_stages())}


DEFAULT_STATE_LABELS_JSON = json.dumps(default_state_labels(), sort_keys=True)

SCRIPT_CORE = """    const TICKET_REF_PATTERN = /\\b(?:[a-z0-9_]+:)?([A-Z][A-Z0-9]*-\\d+)\\b/ig;
    const BOARD_STORAGE_NAMESPACE = `ticket-board:${encodeURIComponent(BOARD_IDENTITY.project)}:${encodeURIComponent(BOARD_IDENTITY.ticketPrefix)}`;
    const LEGACY_PGU_STORAGE_NAMESPACE = 'pgu-ticket-board';
    const IS_LEGACY_PGU_BOARD = BOARD_IDENTITY.project === 'pgu' && BOARD_IDENTITY.ticketPrefix === 'PGU';
    const state = {
      tickets: [],
      screenshots: [],
      errors: [],
      states: [],
      columns: [],
      assignees: [],
      callerRoles: [],
      selectedId: null,
      detailOpen: false,
      showDeferred: false,
      showDone: false,
      showCancelled: false,
      detailDraft: null,
      blockerNoticeFor: '',
      mergeNoticeFor: '',
      complexityAnswer: null,
      eventSource: null,
      eventReconnectTimer: null,
      eventFailures: 0,
      liveUpdateWarning: '',
      loadInFlight: null,
      loadQueued: false,
      loadSequence: 0,
      loadedBuildId: String(window.TICKET_BOARD_BUILD_ID || window.PGU_TICKET_BOARD_BUILD_ID || ''),
      serverBuildId: String(window.TICKET_BOARD_BUILD_ID || window.PGU_TICKET_BOARD_BUILD_ID || ''),
      refreshRequired: false,
      pendingRefreshBuildId: '',
      autoRefreshTimer: null,
      lastActivityAt: Date.now(),
      autoRefreshHandledBuildIds: new Set(),
      pendingCreateScreenshots: [],
      mobileSectionOpen: {},
      lightboxEntry: null,
      cropState: null,
    };

    const mobileSectionMedia = window.matchMedia('(max-width: 900px)');
    const boardEl = document.getElementById('board');
    const assigneeInput = document.getElementById('assigneeInput');
    const createPreviewEl = document.getElementById('createPreview');
    const createPreviewGalleryEl = document.getElementById('createPreviewGallery');
    const createImageInput = document.getElementById('createImageInput');
    const createAttachImageBtn = document.getElementById('createAttachImageBtn');
    const createAttachDropZone = document.getElementById('createAttachDropZone');
    const titleInput = document.getElementById('titleInput');
    const bodyInput = document.getElementById('bodyInput');
    const createDraftInput = document.getElementById('createDraftInput');
    const createBacklogInput = document.getElementById('createBacklogInput');
    const needsUserInput = document.getElementById('needsUserInput');
    const createRegressionInput = document.getElementById('createRegressionInput');
    const showDeferredInput = document.getElementById('showDeferredInput');
    const showDeferredCountEl = document.getElementById('showDeferredCount');
    const showDoneInput = document.getElementById('showDoneInput');
    const showDoneCountEl = document.getElementById('showDoneCount');
    const showCancelledInput = document.getElementById('showCancelledInput');
    const showCancelledCountEl = document.getElementById('showCancelledCount');
    const createBtn = document.getElementById('createBtn');
    const createStatus = document.getElementById('createStatus');
    const createSectionToggleEl = document.getElementById('createSectionToggle');
    const createSectionCountEl = document.getElementById('createSectionCount');
    const createSectionContentEl = document.getElementById('createSectionContent');
    const storePathEl = document.getElementById('storePath');
    const framePathEl = document.getElementById('framePath');
    const refreshLineEl = document.getElementById('refreshLine');
    const errorBoxEl = document.getElementById('errorBox');
    const detailOverlayEl = document.getElementById('detailOverlay');
    const detailModalTitleEl = document.getElementById('detailModalTitle');
    const detailCloseBtn = document.getElementById('detailCloseBtn');
    const detailContentEl = document.getElementById('detailContent');
    const imageLightboxOverlayEl = document.getElementById('imageLightboxOverlay');
    const imageLightboxCloseBtn = document.getElementById('imageLightboxCloseBtn');
    const imageLightboxToolbarEl = document.getElementById('imageLightboxToolbar');
    const imageLightboxImageEl = document.getElementById('imageLightboxImage');
    const imageLightboxCaptionEl = document.getElementById('imageLightboxCaption');
    const imageCropStartBtn = document.getElementById('imageCropStartBtn');
    const imageCropFeedbackInput = document.getElementById('imageCropFeedbackInput');
    const imageCropConfirmBtn = document.getElementById('imageCropConfirmBtn');
    const imageCropCancelBtn = document.getElementById('imageCropCancelBtn');
    const imageCropLayerEl = document.getElementById('imageCropLayer');
    const imageCropBoxEl = document.getElementById('imageCropBox');
    const refreshUpdateBannerEl = document.getElementById('refreshUpdateBanner');
    const refreshUpdateButtonEl = document.getElementById('refreshUpdateButton');

    function formatWhen(raw) {
      const date = new Date(raw);
      return Number.isNaN(date.getTime()) ? raw : date.toLocaleString();
    }

    function setCreateStatus(text, isError = false) {
      createStatus.textContent = text;
      createStatus.style.borderColor = isError ? 'rgba(253,164,175,0.35)' : 'var(--border)';
      createStatus.style.color = isError ? '#fecdd3' : 'var(--text)';
    }

""" + SCRIPT_REFRESH + """    function stateLabel(key) {
      return boardColumns().find((column) => column.key === key)?.label || key;
    }

    const DEFAULT_STATE_LABELS = """ + DEFAULT_STATE_LABELS_JSON + """;
    function normalizeBoardColumns(columns, states) {
      const source = Array.isArray(columns) && columns.length
        ? columns
        : (states || []).map((key) => ({ key, label: DEFAULT_STATE_LABELS[key] || key }));
      return source
        .map((column) => ({
          key: String(column?.key || '').trim(),
          label: String(column?.label || column?.key || '').trim(),
        }))
        .filter((column) => column.key);
    }

    function boardColumns() {
      return state.columns.length ? state.columns : normalizeBoardColumns([], state.states);
    }

    function roleLabel(role) {
      const raw = String(role || '').trim();
      return raw ? raw.charAt(0).toUpperCase() + raw.slice(1) : raw;
    }

    function isImplementerAssignee(role) {
      return ['main', 'app', 'perf', 'ops', 'research'].includes(String(role || '').trim().toLowerCase());
    }

    function mobileSectionsEnabled() {
      return mobileSectionMedia.matches;
    }

    function sectionIsOpen(key) {
      if (!mobileSectionsEnabled()) {
        return true;
      }
      if (!(key in state.mobileSectionOpen)) {
        state.mobileSectionOpen[key] = false;
      }
      return state.mobileSectionOpen[key];
    }

    function toggleSection(key) {
      if (!mobileSectionsEnabled()) {
        return;
      }
      state.mobileSectionOpen[key] = !sectionIsOpen(key);
      if (key === 'new_ticket') {
        renderCreateSection();
        return;
      }
      renderBoard();
    }

    function ticketBlockedReason(ticket) {
      return (ticket.blocked_reason || '').trim();
    }

    function manualBlockedSummary(ticket) {
      const reason = ticketBlockedReason(ticket);
      const unresolved = unresolvedBlockedBy(ticket);
      const manuallyHeld = !!ticket.manually_controlled || !!ticket.parked;
      if (reason && unresolved.length) {
        return `${reason} (blocked by ${formatBlockedByList(unresolved)})`;
      }
      if (reason && manuallyHeld) {
        return reason;
      }
      if (unresolved.length) {
        return `Blocked by ${formatBlockedByList(unresolved)}. Add a blocked reason.`;
      }
      return '';
    }

    function userSignoffSummary(ticket) {
      if (!ticket.needs_user_signoff || !ticket.user_signoff) {
        return '';
      }
      if (ticket.state === 'user_review') {
        return 'UAT signed off. Waiting for Final Sign-Off.';
      }
      if (ticket.state === 'director_review') {
        return 'UAT signed off. In Final Sign-Off.';
      }
      return '';
    }
    function cardAlert(kind, title, text) {
      const alert = document.createElement('div');
      alert.className = `alert card-alert card-alert-${kind}`;
      const strong = document.createElement('strong');
      strong.textContent = title;
      const body = document.createElement('div');
      appendLinkedTicketText(body, text);
      alert.append(strong, body);
      return alert;
    }

    function alertStackForTicket(ticket) {
      const alerts = [];
      const signoffSummary = userSignoffSummary(ticket);
      if (signoffSummary) {
        alerts.push({ kind: 'ok', title: 'Signed Off', text: signoffSummary });
      }
      const blockedSummary = manualBlockedSummary(ticket);
      if (blockedSummary) {
        alerts.push({ kind: 'blocked', title: 'Blocked', text: blockedSummary });
      }
      // SYRD-662: the Director's request of the User, on the card wherever the ticket is; or a wait on the
      // User the board does not admit, which is the Director's to repair.
      const userWait = ticket.user_wait;
      if (userWait && userWait.valid) {
        alerts.push({ kind: 'blocked', title: 'Waiting on the User', text: `The Director asks: ${userWait.request}` });
      } else if (userWait) {
        alerts.push({ kind: 'blocked', title: 'Invalid wait on the User', text: `${userWait.problem}. Repair: ${userWait.repair}.` });
      }
      // SYRD-673: Audit's kick-back would be refused: the board does not know who produced the revision.
      const auditReturn = ticket.audit_return;
      if (auditReturn && !auditReturn.valid) {
        alerts.push({ kind: 'blocked', title: 'Kick-back would be refused', text: `${auditReturn.problem}. Repair: ${auditReturn.repair}.` });
      }
      // SYRD-1025: same-family fallback vs review role independence flag.
      if (typeof crossModelAlerts === 'function') {
        alerts.push(...crossModelAlerts(ticket));
      }
      return alerts;
    }

    function renderAlertStack(ticket, { detail = false } = {}) {
      const alerts = alertStackForTicket(ticket);
      if (!alerts.length) {
        return null;
      }
      const stack = document.createElement('div');
      stack.className = 'alert-stack';
      alerts.forEach((item) => {
        const alert = detail
          ? document.createElement('div')
          : cardAlert(item.kind, item.title, item.text);
        if (detail) {
          alert.className = `alert alert-${item.kind}`;
          const strong = document.createElement('strong');
          strong.textContent = item.title;
          const body = document.createElement('div');
          appendLinkedTicketText(body, item.text);
          alert.append(strong, body);
        }
        stack.appendChild(alert);
      });
      return stack;
    }

    function commentDraftStorageKey(ticketId) {
      return `${BOARD_STORAGE_NAMESPACE}:comment-draft:${ticketId}`;
    }

    function legacyCommentDraftStorageKey(ticketId) {
      return `${LEGACY_PGU_STORAGE_NAMESPACE}:comment-draft:${ticketId}`;
    }

    function ticketIdMatchesBoardIdentity(ticketId) {
      const normalizedId = String(ticketId || '').trim().toUpperCase();
      const prefix = `${BOARD_IDENTITY.ticketPrefix}-`;
      return normalizedId.startsWith(prefix) && /^\\d+$/.test(normalizedId.slice(prefix.length));
    }

    function readPersistentCommentDraft(ticketId) {
      try {
        const key = commentDraftStorageKey(ticketId);
        const current = window.localStorage.getItem(key) || '';
        if (current || !ticketIdMatchesBoardIdentity(ticketId)) {
          return current;
        }
        const legacyKey = legacyCommentDraftStorageKey(ticketId);
        const legacy = window.localStorage.getItem(legacyKey) || '';
        if (legacy) {
          window.localStorage.setItem(key, legacy);
          window.localStorage.removeItem(legacyKey);
        }
        return legacy;
      } catch (error) {
        return '';
      }
    }

    function writePersistentCommentDraft(ticketId, value) {
      try {
        const key = commentDraftStorageKey(ticketId);
        const text = String(value || '');
        if (text) {
          window.localStorage.setItem(key, text);
        } else {
          window.localStorage.removeItem(key);
        }
        if (ticketIdMatchesBoardIdentity(ticketId)) {
          window.localStorage.removeItem(legacyCommentDraftStorageKey(ticketId));
        }
      } catch (error) {
        // localStorage can be unavailable in private or locked-down browsers; the in-memory draft still works.
      }
    }

    function clearPersistentCommentDraft(ticketId) {
      writePersistentCommentDraft(ticketId, '');
      if (state.detailOpen && state.selectedId === ticketId) {
        detailContentEl.querySelectorAll('[data-draft-key="commentText"]').forEach((element) => {
          element.value = '';
          element.dataset.serverValue = '';
        });
      }
    }

    function clearDetailDraft(ticketId = null) {
      if (!ticketId || state.detailDraft?.ticketId === ticketId) {
        state.detailDraft = null;
      }
      if (!ticketId || state.blockerNoticeFor === ticketId) {
        state.blockerNoticeFor = '';
      }
      if (!ticketId || state.mergeNoticeFor === ticketId) {
        state.mergeNoticeFor = '';
      }
      if (!ticketId || state.complexityAnswer?.ticketId === ticketId) {
        state.complexityAnswer = null;
      }
    }

    function markDetailDraftFieldsSaved(ticketId, savedFields) {
      if (!state.detailOpen || state.selectedId !== ticketId || !savedFields || !Object.keys(savedFields).length) {
        return;
      }
      Object.entries(savedFields).forEach(([key, value]) => {
        const normalizedValue = value == null ? '' : String(value);
        detailContentEl.querySelectorAll(`[data-draft-key="${key}"]`).forEach((element) => {
          setDetailDraftFieldValue(element, normalizedValue);
          element.dataset.serverValue = normalizedValue;
        });
      });
      if (state.detailDraft?.ticketId !== ticketId) {
        return;
      }
      Object.keys(savedFields).forEach((key) => {
        delete state.detailDraft.fields[key];
        if (state.detailDraft.activeKey === key) {
          state.detailDraft.activeKey = null;
        }
      });
      if (!Object.keys(state.detailDraft.fields).length) {
        state.detailDraft = null;
      }
    }

    function detailModalIsOpen() {
      return !!(state.detailOpen && selectedTicket());
    }

    function imageLightboxIsOpen() {
      return !!state.lightboxEntry;
    }

    function cropMetadataCaption(entry) {
      const metadata = entry?.metadata || {};
      if (metadata.kind !== 'crop' || !metadata.rect) {
        return '';
      }
      const rect = metadata.rect;
      return metadata.caption
        || `crop of ${metadata.source_name || 'source'} @ ${rect.x},${rect.y},${rect.w},${rect.h}`;
    }

    function syncBodyModalState() {
      document.body.classList.toggle('detail-open', detailModalIsOpen() || imageLightboxIsOpen());
    }

    function syncDetailOverlay() {
      const ticket = selectedTicket();
      const isOpen = detailModalIsOpen();
      detailOverlayEl.hidden = !isOpen;
      syncBodyModalState();
      detailModalTitleEl.textContent = ticket ? `${ticket.id} - ${ticket.title}` : 'Select a ticket';
    }

    function syncImageLightbox() {
      const entry = state.lightboxEntry;
      const isOpen = !!entry;
      imageLightboxOverlayEl.hidden = !isOpen;
      if (isOpen) {
        imageLightboxImageEl.src = previewUrlFor(entry.path);
        imageLightboxImageEl.alt = entry.label;
        const provenance = cropMetadataCaption(entry);
        imageLightboxCaptionEl.textContent = provenance ? `${entry.label} - ${provenance}` : entry.label;
        imageCropStartBtn.hidden = !entry.ticketId;
        imageLightboxToolbarEl.hidden = !entry.ticketId;
      } else {
        imageLightboxImageEl.removeAttribute('src');
        imageLightboxImageEl.alt = '';
        imageLightboxCaptionEl.textContent = '';
        imageLightboxToolbarEl.hidden = true;
      }
      syncCropControls();
      syncBodyModalState();
    }

    function openImageLightbox(entry, ticket = null) {
      if (!entry || !entry.available) {
        return;
      }
      state.cropState = null;
      state.lightboxEntry = {
        path: entry.path,
        label: entry.label || screenshotLabelFor(entry.path),
        metadata: entry.metadata || {},
        ticketId: ticket?.id || '',
      };
      syncImageLightbox();
      imageLightboxCloseBtn.focus();
    }

    function closeImageLightbox() {
      if (!state.lightboxEntry) {
        return;
      }
      state.cropState = null;
      state.lightboxEntry = null;
      syncImageLightbox();
      scheduleAutoRefreshCheck();
    }

    function syncCropControls() {
      const active = !!state.cropState;
      imageCropLayerEl.hidden = !active;
      imageCropConfirmBtn.hidden = !active;
      imageCropCancelBtn.hidden = !active;
      imageCropStartBtn.hidden = active || !state.lightboxEntry?.ticketId;
      imageCropBoxEl.hidden = !active || !state.cropState?.box;
      if (active && state.cropState?.box) {
        const box = state.cropState.box;
        imageCropBoxEl.style.left = `${box.left}px`;
        imageCropBoxEl.style.top = `${box.top}px`;
        imageCropBoxEl.style.width = `${box.width}px`;
        imageCropBoxEl.style.height = `${box.height}px`;
      } else {
        imageCropBoxEl.removeAttribute('style');
      }
    }

    function imageDisplayRectInLayer() {
      const imageRect = imageLightboxImageEl.getBoundingClientRect();
      const layerRect = imageCropLayerEl.getBoundingClientRect();
      return {
        left: imageRect.left - layerRect.left,
        top: imageRect.top - layerRect.top,
        width: imageRect.width,
        height: imageRect.height,
      };
    }

    function clampPointToDisplayedImage(clientX, clientY) {
      const imageRect = imageLightboxImageEl.getBoundingClientRect();
      return {
        x: Math.max(imageRect.left, Math.min(clientX, imageRect.right)) - imageRect.left,
        y: Math.max(imageRect.top, Math.min(clientY, imageRect.bottom)) - imageRect.top,
      };
    }

    function startImageCrop() {
      if (!state.lightboxEntry?.ticketId || !imageLightboxImageEl.complete || !imageLightboxImageEl.naturalWidth) {
        return;
      }
      state.cropState = { dragging: false, start: null, box: null };
      syncCropControls();
      setCreateStatus('Draw a crop rectangle over the image, then attach it to feedback.');
    }

    function cancelImageCrop() {
      state.cropState = null;
      syncCropControls();
      setCreateStatus('Crop cancelled.');
    }

    function cropRectInSourcePixels() {
      if (!state.cropState?.box) {
        throw new Error('draw a crop rectangle first');
      }
      const display = imageDisplayRectInLayer();
      if (display.width <= 0 || display.height <= 0) {
        throw new Error('image is not ready for cropping');
      }
      const box = state.cropState.box;
      const scaleX = imageLightboxImageEl.naturalWidth / display.width;
      const scaleY = imageLightboxImageEl.naturalHeight / display.height;
      const x = Math.round((box.left - display.left) * scaleX);
      const y = Math.round((box.top - display.top) * scaleY);
      const w = Math.round(box.width * scaleX);
      const h = Math.round(box.height * scaleY);
      if (w <= 0 || h <= 0) {
        throw new Error('crop rectangle is too small');
      }
      return { x, y, w, h };
    }

    function setCropBoxFromPoints(start, end) {
      const display = imageDisplayRectInLayer();
      const left = display.left + Math.min(start.x, end.x);
      const top = display.top + Math.min(start.y, end.y);
      const width = Math.abs(end.x - start.x);
      const height = Math.abs(end.y - start.y);
      state.cropState.box = { left, top, width, height };
      syncCropControls();
    }

    async function attachCurrentCrop() {
      if (!state.lightboxEntry?.ticketId) {
        throw new Error('no ticket selected for crop attach');
      }
      const entry = state.lightboxEntry;
      const ticketId = entry.ticketId;
      const rect = cropRectInSourcePixels();
      const feedbackValue = String(imageCropFeedbackInput.value || '').trim();
      const payload = {
        source_path: state.lightboxEntry.path,
        rect,
      };
      if (feedbackValue) {
        payload.feedback_number = Number.parseInt(feedbackValue, 10);
      }
      setCreateStatus(`Attaching crop ${rect.x},${rect.y},${rect.w},${rect.h}…`);
      await updateTicketAction(ticketId, 'crop_attachment', payload, 'user');
      // SYRD-1284: the answer can arrive after the person has opened another picture; close only the picture the crop came from.
      if (state.lightboxEntry === entry) {
        closeImageLightbox();
      }
      await requestBoardReload();
      setCreateStatus(`Attached crop to ${ticketId}.`);
    }

    function openDetail(ticketId) {
      if (state.selectedId !== ticketId) {
        clearDetailDraft();
      }
      state.lightboxEntry = null;
      state.selectedId = ticketId;
      state.detailOpen = true;
      renderBoard();
      renderDetail();
      syncImageLightbox();
    }

    function closeDetail() {
      closeImageLightbox();
      const ticketId = state.selectedId;
      clearDetailDraft(ticketId);
      state.selectedId = null;
      state.detailOpen = false;
      renderBoard();
      renderDetail();
      scheduleAutoRefreshCheck();
    }

    function detailDraftFieldValue(element) {
      if (element.type === 'checkbox') {
        return element.checked ? 'true' : 'false';
      }
      return element.value ?? '';
    }

    function setDetailDraftFieldValue(element, value) {
      if (element.type === 'checkbox') {
        element.checked = String(value) === 'true';
        return;
      }
      element.value = value ?? '';
      // SYRD-1293: a choice the list no longer offers leaves a select showing nothing; show its first, empty, entry.
      if (element.tagName === 'SELECT' && element.selectedIndex < 0) {
        element.selectedIndex = 0;
      }
    }

    function rememberDetailDraft() {
      if (!state.detailOpen) {
        return;
      }
      const ticket = selectedTicket();
      if (!ticket) {
        clearDetailDraft();
        return;
      }
      const fields = {};
      let activeKey = null;
      detailContentEl.querySelectorAll('[data-draft-key]').forEach((element) => {
        const key = element.dataset.draftKey;
        if (!key) {
          return;
        }
        const value = detailDraftFieldValue(element);
        const serverValue = element.dataset.serverValue ?? '';
        const isFocused = element === document.activeElement;
        const isDirty = value !== serverValue;
        if (!isDirty && !isFocused) {
          return;
        }
        const entry = { value };
        if (typeof element.selectionStart === 'number' && typeof element.selectionEnd === 'number') {
          entry.selectionStart = element.selectionStart;
          entry.selectionEnd = element.selectionEnd;
        }
        fields[key] = entry;
        if (isFocused) {
          activeKey = key;
        }
      });
      state.detailDraft = Object.keys(fields).length ? { ticketId: ticket.id, fields, activeKey } : null;
    }

    function bindDetailDraftField(fields, element, key, serverValue) {
      element.dataset.draftKey = key;
      element.dataset.serverValue = serverValue ?? '';
      fields.set(key, element);
    }

    function restoreDetailDraft(ticketId, fields) {
      const draft = state.detailDraft;
      if (!draft || draft.ticketId !== ticketId) {
        return;
      }
      Object.entries(draft.fields).forEach(([key, entry]) => {
        const element = fields.get(key);
        if (!element) {
          return;
        }
        setDetailDraftFieldValue(element, entry.value);
        if (draft.activeKey === key) {
          // SYRD-1294: putting the field back must not scroll the page to it; the reader may be above it.
          element.focus({ preventScroll: true });
          if (typeof entry.selectionStart === 'number' && typeof entry.selectionEnd === 'number') {
            element.setSelectionRange(entry.selectionStart, entry.selectionEnd);
          }
        }
      });
    }

    // Where the User reviews: on a declared board a review stage the User owns, as ticket_board.uat_stage
    // decides it for the UAT steps; on a legacy one, user_review (SYRD-629).
    function ticketIsUserReview(ticket) {
      if (state.workflow) {
        const stage = (state.workflow.stages || []).find((candidate) => candidate.name === ticket.state);
        return !!stage && stage.kind === 'review' && (stage.owners || []).includes('user');
      }
      return ticket.state === 'user_review';
    }

    // Where Audit reviews: on a declared board, a review stage whose gate is
    // needs_audit or whose sign-off is audit_signoff (never a stage-name
    // literal); on a legacy board with no workflow document, 'audit' (SYRD-1013).
    function ticketIsAuditStage(ticket) {
      if (state.workflow) {
        const stage = (state.workflow.stages || []).find((candidate) => candidate.name === ticket.state);
        return !!stage && stage.kind === 'review' && (stage.gate === 'needs_audit' || stage.signoff === 'audit_signoff');
      }
      return ticket.state === 'audit';
    }

    // Whether the card names its assignee: in Implementation (the workflow's
    // implementation stage, or 'in_progress' on a legacy board) and in Audit
    // (the workflow's audit stage, or 'audit' on a legacy board), and nowhere
    // else (SYRD-1013).
    function ticketShowsCardAssignee(ticket) {
      if (state.workflow) {
        const stage = (state.workflow.stages || []).find((candidate) => candidate.name === ticket.state);
        if (stage && stage.kind === 'implementation') {
          return true;
        }
        return ticketIsAuditStage(ticket);
      }
      return ticket.state === 'in_progress' || ticketIsAuditStage(ticket);
    }

    function formatBlockedByList(blockedBy) {
      return (blockedBy || []).join(', ');
    }

    function blockerTicket(id) {
      return state.tickets.find((ticket) => ticket.id === id) || null;
    }

    function unresolvedBlockedBy(ticket) {
      if (Array.isArray(ticket.blockers)) {
        return ticket.blockers
          .filter((blocker) => blocker && !blocker.resolved)
          .map((blocker) => blocker.id);
      }
      return (ticket.blocked_by || []).filter((id) => {
        const blocker = blockerTicket(id);
        return !blocker || !['done', 'cancelled'].includes(blocker.state);
      });
    }

    function blockedBySummary(ticket) {
      const unresolved = unresolvedBlockedBy(ticket);
      if (!unresolved.length) {
        return 'No ticket blockers recorded.';
      }
      return `Blocked by: ${formatBlockedByList(unresolved)}`;
    }

    function availableBlockerTickets(ticket) {
      const currentId = String(ticket?.id || '').toUpperCase();
      return state.tickets
        .filter((candidate) => candidate.id !== currentId && !['done', 'cancelled'].includes(candidate.state))
        .sort(compareTicketsNewestNumberFirst);
    }

    function buildOption(select, value, label) {
      const option = document.createElement('option');
      option.value = value;
      option.textContent = label;
      select.appendChild(option);
    }

""" + SCRIPT_ATTACHMENTS + """    function renderCreatePreview() {
      if (!state.pendingCreateScreenshots.length) {
        createPreviewEl.hidden = true;
        createPreviewGalleryEl.innerHTML = '';
        return;
      }
      createPreviewEl.hidden = false;
      renderAttachmentGallery(
        createPreviewGalleryEl,
        screenshotEntriesForPaths(state.pendingCreateScreenshots),
        'Remove attachment',
        async (path) => {
          state.pendingCreateScreenshots = state.pendingCreateScreenshots.filter((item) => item !== path);
          renderCreatePreview();
        },
      );
    }

    function populateCreateForm() {
      const assigneeValue = assigneeInput.value;
      assigneeInput.innerHTML = '';
      state.assignees.forEach((assignee) => buildOption(assigneeInput, assignee, roleLabel(assignee)));
      if (assigneeValue && Array.from(assigneeInput.options).some((option) => option.value === assigneeValue)) {
        assigneeInput.value = assigneeValue;
      }
      renderCreatePreview();
    }

    function badge(text, isOk) {
      const span = document.createElement('span');
      span.className = `badge ${isOk ? 'ok' : 'bad'}`;
      span.textContent = text;
      return span;
    }

""" + SCRIPT_TICKET_LINKS + """    function ticketNumber(ticketId) {
      const match = /^[A-Z][A-Z0-9]*-(\\d+)$/.exec(ticketId || '');
      return match ? Number.parseInt(match[1], 10) : Number.MAX_SAFE_INTEGER;
    }

    function compareTicketsOldestFirst(left, right) {
      const createdCompare = (left.created || '').localeCompare(right.created || '');
      if (createdCompare !== 0) {
        return createdCompare;
      }
      return ticketNumber(left.id) - ticketNumber(right.id);
    }

    function compareTicketsNewestNumberFirst(left, right) {
      return ticketNumber(right.id) - ticketNumber(left.id);
    }

    function compareTicketsWithActiveWorkFirst(left, right) {
      const leftActive = !!left.active_work_highlight;
      const rightActive = !!right.active_work_highlight;
      if (leftActive !== rightActive) {
        return leftActive ? -1 : 1;
      }
      return compareTicketsOldestFirst(left, right);
    }

    function normalizedParentId(ticket) {
      return String(ticket?.parent_id || '').trim().toUpperCase();
    }

    function directChildTickets(ticket) {
      return state.tickets
        .filter((candidate) => normalizedParentId(candidate) === ticket.id)
        .sort(compareTicketsOldestFirst);
    }

    function childTicketsForBoard(ticket) {
      const seen = new Set();
      const collected = [];
      const visit = (parent) => {
        directChildTickets(parent).forEach((child) => {
          if (seen.has(child.id)) {
            return;
          }
          seen.add(child.id);
          collected.push(child);
          visit(child);
        });
      };
      visit(ticket);
      return collected;
    }

    function columnTicketCount(columnKey) {
      return columnTickets(columnKey).length;
    }

    function columnTickets(columnKey) {
      return state.tickets
        .filter((ticket) => ticket.state === columnKey && planTicketShown(ticket))  // SYRD-850: the deliverable filter
        .sort(compareTicketsWithActiveWorkFirst);
    }

    function visibleColumns() {
      return boardColumns().filter((column) => {
        if (column.key === 'backlog' && !state.showDeferred) {
          return false;
        }
        if (column.key === 'done' && !state.showDone) {
          return false;
        }
        if (column.key === 'cancelled' && !state.showCancelled) {
          return false;
        }
        return true;
      });
    }

    function renderStateVisibilityToggles() {
      const deferredCount = columnTicketCount('backlog');
      const doneCount = columnTicketCount('done');
      const cancelledCount = columnTicketCount('cancelled');
      showDeferredInput.checked = state.showDeferred;
      showDeferredCountEl.textContent = `(${deferredCount})`;
      showDoneInput.checked = state.showDone;
      showDoneCountEl.textContent = `(${doneCount})`;
      showCancelledInput.checked = state.showCancelled;
      showCancelledCountEl.textContent = `(${cancelledCount})`;
    }

    function renderCreateSection() {
      if (!createSectionToggleEl || !createSectionContentEl) {
        return;
      }
      const isOpen = sectionIsOpen('new_ticket');
      createSectionToggleEl.setAttribute('aria-expanded', String(isOpen));
      createSectionContentEl.hidden = !isOpen;
      if (createSectionCountEl) {
        createSectionCountEl.hidden = true;
        createSectionCountEl.textContent = '';
      }
    }

    function syncBoardGridColumns(columns) {
      if (mobileSectionsEnabled()) {
        boardEl.style.gridTemplateColumns = '1fr';
        boardEl.style.minWidth = '0';
        return;
      }
      const columnCount = Math.max(columns.length, 1);
      const minColumnWidth = 205;
      const columnGap = 16;
      const minBoardWidth = (columnCount * minColumnWidth) + ((columnCount - 1) * columnGap);
      boardEl.style.gridTemplateColumns = `repeat(${columnCount}, minmax(${minColumnWidth}px, 1fr))`;
      boardEl.style.minWidth = `max(100%, ${minBoardWidth}px)`;
    }

    function renderBoard() {
      const stripAnchor = stripStageAnchor();  // SYRD-722: a redraw keeps the stage the User was looking at
      boardEl.innerHTML = '';
      const columns = visibleColumns();
      syncBoardGridColumns(columns);
      columns.forEach((column) => {
        const columnEl = document.createElement('section');
        columnEl.className = 'column';
        columnEl.dataset.stage = column.key;
        const tickets = columnTickets(column.key);
        const ticketCount = columnTicketCount(column.key);
        const sectionKey = `column:${column.key}`;
        const isOpen = sectionIsOpen(sectionKey);
        const head = document.createElement(mobileSectionsEnabled() ? 'button' : 'div');
        head.className = 'column-head';
        if (mobileSectionsEnabled()) {
          head.type = 'button';
          head.setAttribute('aria-expanded', String(isOpen));
          head.addEventListener('click', () => {
            toggleSection(sectionKey);
          });
        }
        const titleWrap = document.createElement('div');
        titleWrap.className = 'mobile-section-title-wrap';
        const title = document.createElement('div');
        title.className = 'column-title mobile-section-title';
        title.textContent = column.label;
        titleWrap.appendChild(title);
        if (ticketCount) {
          const inlineCount = document.createElement('span');
          inlineCount.className = 'mobile-section-count';
          inlineCount.textContent = `(${ticketCount})`;
          titleWrap.appendChild(inlineCount);
        }
        const count = document.createElement('div');
        count.className = 'count';
        count.textContent = ticketCount;
        count.hidden = ticketCount === 0;
        const chevron = document.createElement('span');
        chevron.className = 'mobile-section-chevron';
        chevron.setAttribute('aria-hidden', 'true');
        chevron.textContent = '▾';
        head.append(titleWrap, count, chevron);
        columnEl.appendChild(head);
        const body = document.createElement('div');
        body.className = 'column-body';
        body.hidden = !isOpen;
        if (!tickets.length) {
          const empty = document.createElement('div');
          empty.className = 'empty';
          empty.textContent = 'No tickets in this state.';
          body.appendChild(empty);
        }
        tickets.forEach((ticket) => body.appendChild(renderCard(ticket)));
        columnEl.appendChild(body);
        boardEl.appendChild(columnEl);
      });
      restoreStripStageAnchor(stripAnchor);
    }

    // The highlight says whose current work a ticket is; it never said the
    // owner was told. MEFP-1 was highlighted as Ops's work while its only
    // notice was dead-lettered (SYRD-264), and a notice can be sent and never
    // seen to arrive (SYRD-268). The highlight stays the card's only cue --
    // the User found a status line beside it redundant (SYRD-266) -- so why a
    // notice has not arrived is on the card's hover and in the ticket view.
    // Empty when the notice was delivered: nothing is claimed either way.
    function activeWorkDeliveryHint(ticket) {
      const delivery = ticket.active_work_delivery || {};
      if (!ticket.active_work_highlight || !delivery.state || delivery.state === 'delivered') {
        return '';
      }
      const owner = roleLabel(ticket.active_work_owner_role || ticket.assignee);
      let summary;
      if (delivery.state === 'failed') {
        summary = `Not delivered to ${owner}: ${delivery.reason || 'failed'}`;
      } else if (delivery.state === 'pending') {
        const tries = delivery.attempts ? ` (attempt ${delivery.attempts})` : '';
        summary = `Not yet delivered to ${owner}${tries}`;
      } else if (delivery.state === 'unconfirmed') {
        summary = `Sent to ${owner}, not confirmed received`;
      } else if (delivery.state === 'dropped') {
        summary = `Handoff dropped for ${owner}: ${delivery.reason || 'dropped'}`;
      } else {
        summary = `No notice recorded for ${owner}`;
      }
      const reason = (delivery.state === 'failed' || delivery.state === 'dropped')
        ? ''
        : (delivery.waiting_because || delivery.reason);
      return [summary, reason, delivery.at, delivery.next_attempt_at && `next try ${delivery.next_attempt_at}`]
        .filter(Boolean).join(' · ');
    }

    function renderCard(ticket) {
      const card = document.createElement('article');
      card.className = 'card';
      if (manualBlockedSummary(ticket)) {
        card.classList.add('card-blocked');
      }
      if (userSignoffSummary(ticket)) {
        card.classList.add('card-signed-off');
      }
      if (ticket.active_work_highlight) {
        card.classList.add('card-active-work');
        const hint = activeWorkDeliveryHint(ticket);
        if (hint) {
          card.title = hint;
        }
      }
      if (ticket.id === state.selectedId) {
        card.classList.add('selected');
      }
      card.addEventListener('click', () => openDetail(ticket.id));

      const top = document.createElement('div');
      top.className = 'card-top';
      const titleWrap = document.createElement('div');
      titleWrap.className = 'card-title-wrap';
      const idEl = document.createElement('div');
      idEl.className = 'card-id';
      idEl.textContent = ticket.id;
      const titleEl = document.createElement('div');
      titleEl.className = 'card-title';
      titleEl.textContent = ticket.title;
      titleWrap.append(idEl, titleEl);
      if (ticketShowsCardAssignee(ticket) && roleLabel(ticket.assignee)) {
        const assigneeLine = document.createElement('div');
        assigneeLine.className = 'card-assignee';
        const assigneeValue = document.createElement('span');
        assigneeValue.className = 'card-assignee-value';
        assigneeValue.textContent = roleLabel(ticket.assignee);
        assigneeLine.appendChild(assigneeValue);
        titleWrap.appendChild(assigneeLine);
      }
      if (ticket.needs_user_signoff && ticket.state === 'user_review') {
        const signoffState = document.createElement('div');
        signoffState.className = `card-signoff-state ${ticket.user_signoff ? 'signed' : 'pending'}`;
        signoffState.textContent = ticket.user_signoff ? 'Signed Off ✓' : 'Awaiting Sign-off';
        titleWrap.appendChild(signoffState);
      }
      top.appendChild(titleWrap);

      const badges = document.createElement('div');
      badges.className = 'badge-row';
      badges.appendChild(badge(`audit ${ticket.needs_audit === false ? 'skip' : (ticket.audit_signoff ? '✓' : '✗')}`, ticket.needs_audit === false || ticket.audit_signoff));
      if (ticket.regression) {
        badges.appendChild(badge('regression', false));
      }
      const unresolvedBlockers = unresolvedBlockedBy(ticket);
      if (unresolvedBlockers.length) {
        badges.appendChild(badge(
          unresolvedBlockers.length === 1 ? `blocked ${unresolvedBlockers[0]}` : `blocked ${unresolvedBlockers.length}`,
          false,
        ));
      }
      if (ticket.needs_user_signoff) {
        badges.appendChild(badge(`user ${ticket.user_signoff ? '✓' : '✗'}`, ticket.user_signoff));
      }
      card.append(top, badges);
      const alerts = renderAlertStack(ticket);
      if (alerts) {
        card.appendChild(alerts);
      }
      if (ticketScreenshotEntries(ticket).some((entry) => !entry.available)) {
        const missing = document.createElement('div');
        missing.className = 'soft-note';
        missing.textContent = 'image unavailable';
        card.appendChild(missing);
      }
      return card;
    }
"""
