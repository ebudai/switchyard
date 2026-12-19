"""Safe DOM-only Markdown subset renderer for the UAT panel and ticket comments (SYRD-1029).

Renders a bounded, sanitized Markdown subset strictly with DOM APIs (`createElement`,
`createTextNode`, `textContent`, `setAttribute`) -- never `innerHTML` -- so raw HTML
always displays as literal text:

- Paragraphs (preserving single-newline line breaks inside a paragraph)
- Bold (`**...**`, `__...__`), italic (`*...*`, `_..._`), and nested combinations
  with CommonMark flanking rules (so `snake_case_names` and `2 * 3` stay literal)
- Ordered and unordered lists with nesting and indented continuation / code blocks
- Safe Markdown links (`[label](target)` for absolute `http:`/`https:` URLs only,
  with balanced parentheses and no whitespace; unsafe/malformed links stay literal)
- Inline code spans (single or multi-backtick) and fenced code blocks (with Copy)
- Optional ticket-reference buttons outside code spans and links (for comments)
"""

from __future__ import annotations

SCRIPT_MARKDOWN = r"""
    const MD_PUNCT = /[\p{P}\p{S}]/u;
    const MD_MAX_LIST_DEPTH = 16;

    // Whether a link may open its target: an absolute http or https URL, nothing else (SYRD-729).
    function mdLinkSafe(target) {
      try {
        return ['http:', 'https:'].includes(new URL(target).protocol);
      } catch (failure) {
        return false;
      }
    }

    function mdMeasureIndent(raw) {
      let cols = 0;
      for (let i = 0; i < raw.length; i += 1) {
        if (raw[i] === ' ') {
          cols += 1;
        } else if (raw[i] === '\t') {
          cols += 4 - (cols % 4);
        } else {
          break;
        }
      }
      return cols;
    }

    function mdStripIndent(line, maxCols) {
      if (maxCols <= 0) {
        return line;
      }
      let cols = 0;
      let idx = 0;
      while (idx < line.length && cols < maxCols) {
        if (line[idx] === ' ') {
          cols += 1;
          idx += 1;
        } else if (line[idx] === '\t') {
          const step = 4 - (cols % 4);
          if (cols + step > maxCols) {
            return ' '.repeat(cols + step - maxCols) + line.slice(idx + 1);
          }
          cols += step;
          idx += 1;
        } else {
          break;
        }
      }
      return line.slice(idx);
    }

    function mdCodeBlock(content, copyable) {
      const block = document.createElement('div');
      block.className = 'uat-code-block';
      const pre = document.createElement('pre');
      const code = document.createElement('code');
      code.textContent = content;
      pre.appendChild(code);
      block.appendChild(pre);
      if (copyable) {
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
        block.appendChild(copy);
      }
      return block;
    }

    function mdAppendTicketRefs(parent, text) {
      if (!text) {
        return;
      }
      let cursor = 0;
      TICKET_REF_PATTERN.lastIndex = 0;
      let match = TICKET_REF_PATTERN.exec(text);
      while (match) {
        if (match.index > cursor) {
          parent.appendChild(document.createTextNode(text.slice(cursor, match.index)));
        }
        parent.appendChild(buildTicketReference(match[1], match[0]));
        cursor = match.index + match[0].length;
        match = TICKET_REF_PATTERN.exec(text);
      }
      if (cursor < text.length) {
        parent.appendChild(document.createTextNode(text.slice(cursor)));
      }
    }

    // Linear-time inline tokenizer + CommonMark-style delimiter matcher (SYRD-1029).
    function mdAppendInline(parent, text, options = {}) {
      if (!text) {
        return;
      }
      const allowLinks = options.allowLinks !== false;
      const ticketLinks = !!options.ticketLinks && typeof buildTicketReference === 'function';
      const tokens = [];
      let backtickRuns = null;
      const ensureBackticks = () => {
        if (backtickRuns) {
          return backtickRuns;
        }
        backtickRuns = new Map();
        let scan = pos;
        while (scan < text.length) {
          const hit = text.indexOf('`', scan);
          if (hit < 0) {
            break;
          }
          let end = hit;
          while (end < text.length && text[end] === '`') {
            end += 1;
          }
          const len = end - hit;
          let bucket = backtickRuns.get(len);
          if (!bucket) {
            bucket = { starts: [], cursor: 0 };
            backtickRuns.set(len, bucket);
          }
          bucket.starts.push(hit);
          scan = end;
        }
        return backtickRuns;
      };
      // Match balanced '('...')' within each non-whitespace run once (strictly O(n) even with unmatched '(' + ')').
      let parenRunEnd = -1;
      let parenMatches = new Map();
      const matchCloseParen = (openParen) => {
        if (openParen >= parenRunEnd) {
          parenMatches = new Map();
          const pStack = [];
          let scan = openParen;
          while (scan < text.length && !/\s/.test(text[scan])) {
            const c = text[scan];
            if (c === '(') {
              pStack.push(scan);
            } else if (c === ')' && pStack.length > 0) {
              parenMatches.set(pStack.pop(), scan);
            }
            scan += 1;
          }
          parenRunEnd = scan;
        }
        return parenMatches.has(openParen) ? parenMatches.get(openParen) : -1;
      };
      const pushText = (str) => {
        if (!str) {
          return;
        }
        if (tokens.length && tokens[tokens.length - 1].type === 'text') {
          tokens[tokens.length - 1].text += str;
        } else {
          tokens.push({ type: 'text', text: str });
        }
      };

      const special = /[`\\\[*_]/g;
      let pos = 0;
      while (pos < text.length) {
        special.lastIndex = pos;
        const found = special.exec(text);
        if (!found) {
          pushText(text.slice(pos));
          break;
        }
        if (found.index > pos) {
          pushText(text.slice(pos, found.index));
        }
        pos = found.index;
        const ch = text[pos];

        if (ch === '`') {
          let runEnd = pos;
          while (runEnd < text.length && text[runEnd] === '`') {
            runEnd += 1;
          }
          const k = runEnd - pos;
          const bucket = ensureBackticks().get(k);
          let closeAt = -1;
          if (bucket) {
            while (bucket.cursor < bucket.starts.length && bucket.starts[bucket.cursor] <= pos) {
              bucket.cursor += 1;
            }
            if (bucket.cursor < bucket.starts.length) {
              closeAt = bucket.starts[bucket.cursor];
            }
          }
          if (closeAt >= 0) {
            let codeText = text.slice(runEnd, closeAt);
            if (codeText.length >= 2 && codeText.startsWith(' ') && codeText.endsWith(' ') && /[^ ]/.test(codeText)) {
              codeText = codeText.slice(1, -1);
            }
            tokens.push({ type: 'code', text: codeText });
            pos = closeAt + k;
            continue;
          }
          pushText(text.slice(pos, runEnd));
          pos = runEnd;
          continue;
        }

        if (ch === '\\') {
          if (pos + 1 < text.length && '*_`['.includes(text[pos + 1])) {
            pushText(text[pos + 1]);
            pos += 2;
          } else {
            pushText('\\');
            pos += 1;
          }
          continue;
        }

        if (ch === '[') {
          if (allowLinks) {
            let j = pos + 1;
            let closeBracket = -1;
            while (j < text.length) {
              const c = text[j];
              if (c === ']') {
                closeBracket = j;
                break;
              }
              if (c === '[' || c === '\n') {
                break;
              }
              j += 1;
            }
            if (closeBracket > pos + 1 && text[closeBracket + 1] === '(') {
              const targetEnd = matchCloseParen(closeBracket + 1);
              if (targetEnd >= 0) {
                const label = text.slice(pos + 1, closeBracket);
                const target = text.slice(closeBracket + 2, targetEnd);
                if (mdLinkSafe(target)) {
                  tokens.push({ type: 'link', label, href: target });
                } else {
                  pushText(text.slice(pos, targetEnd + 1));
                }
                pos = targetEnd + 1;
                continue;
              }
            }
          }
          pushText('[');
          pos += 1;
          continue;
        }

        // Emphasis delimiter run: * or _.
        let runEnd = pos;
        while (runEnd < text.length && text[runEnd] === ch) {
          runEnd += 1;
        }
        const len = runEnd - pos;
        const prevChar = pos > 0 ? text[pos - 1] : '';
        const nextChar = runEnd < text.length ? text[runEnd] : '';
        const prevSpace = !prevChar || /\s/.test(prevChar);
        const nextSpace = !nextChar || /\s/.test(nextChar);
        const prevPunct = !!prevChar && MD_PUNCT.test(prevChar);
        const nextPunct = !!nextChar && MD_PUNCT.test(nextChar);
        const leftFlanking = !nextSpace && (!nextPunct || prevSpace || prevPunct);
        const rightFlanking = !prevSpace && (!prevPunct || nextSpace || nextPunct);
        const canOpen = ch === '_' ? (leftFlanking && (!rightFlanking || prevPunct)) : leftFlanking;
        const canClose = ch === '_' ? (rightFlanking && (!leftFlanking || nextPunct)) : rightFlanking;
        if (!canOpen && !canClose) {
          pushText(text.slice(pos, runEnd));
        } else {
          tokens.push({ type: 'delim', ch, count: len, orig: len, canOpen, canClose });
        }
        pos = runEnd;
      }

      // Match emphasis pairs using CommonMark delimiter-stack rules with per-key bottom pointers (O(n)).
      const openTags = new Map();
      const closeTags = new Map();
      const openers = [];
      const bottoms = new Map();
      for (let i = 0; i < tokens.length; i += 1) {
        const tok = tokens[i];
        if (tok.type !== 'delim') {
          continue;
        }
        while (tok.canClose && tok.count > 0) {
          const key = `${tok.ch}:${tok.orig % 3}:${tok.canOpen ? 1 : 0}`;
          const bottom = bottoms.has(key) ? bottoms.get(key) : -1;
          let matched = false;
          for (let k = openers.length - 1; k >= 0; k -= 1) {
            const j = openers[k];
            if (j <= bottom) {
              break;
            }
            const opener = tokens[j];
            if (opener.ch !== tok.ch || opener.count <= 0) {
              continue;
            }
            if ((opener.canClose || tok.canOpen)
                && (opener.orig + tok.orig) % 3 === 0
                && (opener.orig % 3 !== 0 || tok.orig % 3 !== 0)) {
              continue;
            }
            const use = (opener.count >= 2 && tok.count >= 2) ? 2 : 1;
            const tag = use === 2 ? 'strong' : 'em';
            if (!openTags.has(j)) {
              openTags.set(j, []);
            }
            if (!closeTags.has(i)) {
              closeTags.set(i, []);
            }
            openTags.get(j).unshift(tag);
            closeTags.get(i).push(tag);
            opener.count -= use;
            tok.count -= use;
            openers.length = k + (opener.count > 0 ? 1 : 0);
            matched = true;
            break;
          }
          if (!matched) {
            bottoms.set(key, i);
            break;
          }
        }
        if (tok.canOpen && tok.count > 0) {
          openers.push(i);
        }
      }

      // Build DOM nodes, coalescing adjacent text runs into single Text nodes.
      const stack = [parent];
      let pendingText = '';
      const flushText = () => {
        if (!pendingText) {
          return;
        }
        const cur = stack[stack.length - 1];
        if (ticketLinks) {
          mdAppendTicketRefs(cur, pendingText);
        } else {
          cur.appendChild(document.createTextNode(pendingText));
        }
        pendingText = '';
      };

      for (let i = 0; i < tokens.length; i += 1) {
        const tok = tokens[i];
        if (tok.type === 'text') {
          pendingText += tok.text;
        } else if (tok.type === 'code') {
          flushText();
          const code = document.createElement('code');
          code.textContent = tok.text;
          stack[stack.length - 1].appendChild(code);
        } else if (tok.type === 'link') {
          flushText();
          const link = document.createElement('a');
          link.setAttribute('href', tok.href);
          link.target = '_blank';
          link.rel = 'noopener noreferrer';
          mdAppendInline(link, tok.label, { allowLinks: false, ticketLinks: false });
          stack[stack.length - 1].appendChild(link);
        } else if (tok.type === 'delim') {
          const closes = closeTags.get(i);
          if (closes && closes.length) {
            flushText();
            for (let c = 0; c < closes.length; c += 1) {
              if (stack.length > 1) {
                stack.pop();
              }
            }
          }
          if (tok.count > 0) {
            pendingText += tok.ch.repeat(tok.count);
          }
          const opens = openTags.get(i);
          if (opens && opens.length) {
            flushText();
            for (let o = 0; o < opens.length; o += 1) {
              const el = document.createElement(opens[o]);
              stack[stack.length - 1].appendChild(el);
              stack.push(el);
            }
          }
        }
      }
      flushText();
    }

    function mdParseFenceOpen(line) {
      const match = /^([ \t]*)(`{3,})([^`]*)$/.exec(line);
      if (!match) {
        return null;
      }
      return { indent: mdMeasureIndent(match[1]), len: match[2].length };
    }

    function mdIsFenceClose(line, fenceLen) {
      const match = /^[ \t]*(`{3,})[ \t]*$/.exec(line);
      return !!match && match[1].length >= fenceLen;
    }

    function mdParseListItem(line) {
      const ul = /^([ \t]*)([-*+])[ \t]+(.+)$/.exec(line);
      if (ul && ul[3].trim()) {
        return { tag: 'ul', indent: mdMeasureIndent(ul[1]), start: 1, content: ul[3] };
      }
      const ol = /^([ \t]*)(\d{1,9})([.)])[ \t]+(.+)$/.exec(line);
      if (ol && ol[4].trim()) {
        return { tag: 'ol', indent: mdMeasureIndent(ol[1]), start: Number.parseInt(ol[2], 10), content: ol[4] };
      }
      return null;
    }

    // Render a safe Markdown subset into a DocumentFragment with zero raw HTML.
    function renderSafeMarkdown(text, options = {}) {
      const copyableCode = options.copyableCode !== false;
      const inlineOpts = { allowLinks: true, ticketLinks: !!options.ticketLinks };
      const fragment = document.createDocumentFragment();
      const normalized = String(text || '').replace(/\r\n?/g, '\n');
      if (!normalized) {
        return fragment;
      }
      const lines = normalized.split('\n');
      let paragraphLines = [];
      const listStack = [];
      let pendingListBlank = false;

      const flushParagraph = () => {
        if (!paragraphLines.length) {
          return;
        }
        const p = document.createElement('p');
        mdAppendInline(p, paragraphLines.join('\n'), inlineOpts);
        fragment.appendChild(p);
        paragraphLines = [];
      };

      const closeLists = () => {
        listStack.length = 0;
        pendingListBlank = false;
      };

      const consumeFencedCode = (startIdx, fenceLen, stripCols) => {
        const body = [];
        let j = startIdx + 1;
        while (j < lines.length) {
          if (mdIsFenceClose(lines[j], fenceLen)) {
            j += 1;
            break;
          }
          body.push(mdStripIndent(lines[j], stripCols));
          j += 1;
        }
        return { block: mdCodeBlock(body.join('\n'), copyableCode), nextIdx: j };
      };

      let i = 0;
      while (i < lines.length) {
        const line = lines[i];

        if (/^[ \t]*$/.test(line)) {
          flushParagraph();
          if (listStack.length) {
            let k = i + 1;
            while (k < lines.length && /^[ \t]*$/.test(lines[k])) {
              k += 1;
            }
            if (k >= lines.length) {
              closeLists();
              i = k;
              continue;
            }
            const nextItem = mdParseListItem(lines[k]);
            if (nextItem && nextItem.indent >= listStack[0].indent) {
              i = k;
              continue;
            }
            const nextIndent = mdMeasureIndent(lines[k]);
            if (nextIndent > listStack[0].indent) {
              while (listStack.length > 1 && listStack[listStack.length - 1].indent >= nextIndent) {
                listStack.pop();
              }
              if (listStack[listStack.length - 1].lastLi) {
                pendingListBlank = true;
                i = k;
                continue;
              }
            }
            closeLists();
            i = k;
            continue;
          }
          i += 1;
          continue;
        }

        const fence = mdParseFenceOpen(line);
        if (fence) {
          flushParagraph();
          if (listStack.length && fence.indent > listStack[0].indent) {
            while (listStack.length > 1 && listStack[listStack.length - 1].indent >= fence.indent) {
              listStack.pop();
            }
            const targetLi = listStack[listStack.length - 1].lastLi;
            const { block, nextIdx } = consumeFencedCode(i, fence.len, fence.indent);
            if (targetLi) {
              targetLi.appendChild(block);
            } else {
              fragment.appendChild(block);
            }
            pendingListBlank = false;
            i = nextIdx;
            continue;
          }
          closeLists();
          const { block, nextIdx } = consumeFencedCode(i, fence.len, 0);
          fragment.appendChild(block);
          i = nextIdx;
          continue;
        }

        const item = mdParseListItem(line);
        if (item && (paragraphLines.length === 0 || item.tag === 'ul' || item.start === 1)) {
          flushParagraph();
          pendingListBlank = false;
          while (listStack.length > 0 && listStack[listStack.length - 1].indent > item.indent) {
            listStack.pop();
          }
          if (listStack.length > 0
              && listStack[listStack.length - 1].indent === item.indent
              && listStack[listStack.length - 1].tag !== item.tag) {
            listStack.pop();
          }
          if (listStack.length === 0
              || (listStack[listStack.length - 1].indent < item.indent && listStack.length < MD_MAX_LIST_DEPTH)) {
            const listEl = document.createElement(item.tag);
            if (item.tag === 'ol' && item.start !== 1) {
              listEl.start = item.start;
            }
            const host = listStack.length ? (listStack[listStack.length - 1].lastLi || fragment) : fragment;
            host.appendChild(listEl);
            listStack.push({ tag: item.tag, indent: item.indent, el: listEl, lastLi: null });
          }
          const li = document.createElement('li');
          mdAppendInline(li, item.content, inlineOpts);
          listStack[listStack.length - 1].el.appendChild(li);
          listStack[listStack.length - 1].lastLi = li;
          i += 1;
          continue;
        }

        if (listStack.length) {
          const indent = mdMeasureIndent(line);
          if (indent > listStack[0].indent) {
            while (listStack.length > 1 && listStack[listStack.length - 1].indent >= indent) {
              listStack.pop();
            }
            const targetLi = listStack[listStack.length - 1].lastLi;
            if (targetLi) {
              const last = targetLi.lastChild;
              const afterBlock = !!last && last.nodeType === 1 && ['UL', 'OL', 'DIV'].includes(last.tagName);
              if (!afterBlock) {
                targetLi.appendChild(document.createTextNode(pendingListBlank ? '\n\n' : '\n'));
              }
              mdAppendInline(targetLi, line.trim(), inlineOpts);
              pendingListBlank = false;
              i += 1;
              continue;
            }
          }
          closeLists();
        }

        paragraphLines.push(line);
        i += 1;
      }

      flushParagraph();
      return fragment;
    }
"""

STYLE_MARKDOWN = """
    .md-content p { margin: 0 0 0.45em; }
    .md-content p:last-child { margin-bottom: 0; }
    .md-content ul, .md-content ol { margin: 0.25em 0 0.45em; padding-left: 1.4em; }
    .md-content ul:first-child, .md-content ol:first-child { margin-top: 0; }
    .md-content ul:last-child, .md-content ol:last-child { margin-bottom: 0; }
    .md-content li { margin: 0.12em 0; }
    .md-content li > ul, .md-content li > ol { margin: 0.18em 0 0.12em; padding-left: 1.3em; }
    .md-content ul { list-style-type: disc; }
    .md-content ul ul { list-style-type: circle; }
    .md-content ul ul ul { list-style-type: square; }
    .md-content ol { list-style-type: decimal; }
    .md-content strong { font-weight: 700; }
    .md-content em { font-style: italic; }
    .md-content code { font-family: ui-monospace, monospace; background: rgba(255, 255, 255, 0.1); padding: 0 3px;
                       border-radius: 3px; }
    .md-content a { color: var(--accent); text-decoration: underline; }
    .md-content .uat-code-block pre code { background: transparent; padding: 0; user-select: text; }
    .md-content .uat-code-block pre { white-space: pre; padding-right: 4.5em; }
    .md-content .uat-copy { width: auto; padding: 2px 8px; }
"""
