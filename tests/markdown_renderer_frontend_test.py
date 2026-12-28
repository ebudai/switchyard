#!/usr/bin/env python3
"""SYRD-1029: unit tests for the safe DOM-only Markdown subset renderer (`frontend_script_markdown.py`).

Exercises `renderSafeMarkdown` directly in Node's `vm` against a strict mock DOM that forbids
`innerHTML`, verifying:
- bold (`**`, `__`), italic (`*`, `_`), bold+italic (`***`), and nested emphasis;
- SYRD-1029's exact mimic-question UAT text (`**Q1, how often mimics appear:** **about 15% of chests…**`);
- CommonMark flanking rules (`snake_case_name`, `2 * 3 * 4`, unclosed delimiters stay literal);
- ordered and unordered lists with arbitrary nesting, mixed types, start offsets, blank-line
  continuations, paragraph interruption rules, and indented fenced code blocks inside list items;
- inline code (single and multi-backtick) and fenced code blocks (with/without language tag,
  4-backtick outer fence, unclosed fence at EOF) keeping Markdown and HTML literal;
- safe `http:` / `https:` links (with balanced parens and formatted labels) vs unsafe/malformed
  links (`javascript:`, `data:`, `vbscript:`, relative, scheme-relative, spaced, unclosed);
- zero raw HTML interpretation (`<script>`, `<img onerror>`, `<svg onload>`, `<b>`, `<a>`);
- ticket reference buttons in comment mode (`ticketLinks: true`) outside code and links, and
  disabled in UAT mode (`ticketLinks: false`);
- linear-time performance on 3 MB log-style text and adversarial delimiter/bracket/backtick runs.
"""

from __future__ import annotations

import json
import shutil
import subprocess
import sys
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from scripts.ticket_board import frontend  # noqa: E402
from scripts.ticket_board import frontend_script_core as core  # noqa: E402
from scripts.ticket_board import frontend_script_markdown as md  # noqa: E402
from scripts.ticket_board import frontend_script_ticket_links as links  # noqa: E402

CHECKS = 0


def check(condition: object, detail: str) -> None:
    global CHECKS
    assert condition, f"FAILED CHECK: {detail}"
    CHECKS += 1


HARNESS = r'''const fs = require('fs');
const vm = require('vm');
const patternSource = fs.readFileSync(process.argv[2], 'utf8');
const linksSource = fs.readFileSync(process.argv[3], 'utf8');
const mdSource = fs.readFileSync(process.argv[4], 'utf8');

function makeNode(tag) {
  const node = {
    nodeType: tag === '#fragment' ? 11 : 1,
    tagName: tag.toUpperCase(),
    tag,
    className: '',
    attrs: {},
    children: [],
    listeners: {},
    textContent: '',
    classes: [],
    get lastChild() { return this.children.length ? this.children[this.children.length - 1] : null; },
    setAttribute(k, v) { this.attrs[k] = String(v); },
    getAttribute(k) { return Object.prototype.hasOwnProperty.call(this.attrs, k) ? this.attrs[k] : null; },
    addEventListener(k, fn) { (this.listeners[k] = this.listeners[k] || []).push(fn); },
    appendChild(child) {
      if (child.nodeType === 11) {
        this.children.push(...child.children);
        child.children = [];
      } else {
        this.children.push(child);
      }
      return child;
    },
    append(...cs) { cs.forEach((c) => this.appendChild(c)); },
  };
  Object.defineProperty(node, 'innerHTML', {
    get() { throw new Error('innerHTML read is forbidden'); },
    set() { throw new Error('innerHTML write is forbidden'); },
  });
  node.classList = { add: (c) => node.classes.push(c) };
  return node;
}

const state = {
  selectedId: null,
  tickets: [
    { id: 'PGU-1', title: 'One', state: 'in_progress' },
    { id: 'SYRD-1029', title: 'Markdown UAT', state: 'in_progress' },
  ],
};
const ctx = {
  state,
  console,
  URL,
  document: {
    createElement: (tag) => makeNode(tag),
    createDocumentFragment: () => makeNode('#fragment'),
    createTextNode: (text) => ({ nodeType: 3, tag: '#text', data: String(text) }),
  },
  openDetail: () => {},
  stateLabel: (k) => k,
  navigator: { clipboard: { writeText: async () => {} } },
};
vm.createContext(ctx);
vm.runInContext(`${patternSource};\n${linksSource};\n${mdSource};\nglobalThis.renderSafeMarkdown = renderSafeMarkdown;\nglobalThis.mdLinkSafe = mdLinkSafe;`, ctx);

function ser(node) {
  if (node.nodeType === 3) return ['text', node.data];
  const out = { tag: node.tag };
  if (node.className) out.className = node.className;
  if (node.classes.length) out.classes = node.classes;
  if (Object.keys(node.attrs).length) out.attrs = node.attrs;
  if (node.target) out.target = node.target;
  if (node.rel) out.rel = node.rel;
  if (node.start !== undefined) out.start = node.start;
  if (node.disabled) out.disabled = true;
  if (node.textContent) out.text = node.textContent;
  if (node.children.length) out.children = node.children.map(ser);
  return out;
}

function render(text, opts = {}) {
  const root = makeNode('div');
  root.appendChild(ctx.renderSafeMarkdown(text, opts));
  return root.children.map(ser);
}

const cases = {
  empty: [render(''), render(null), render(undefined)],
  mimic: render('**Q1, how often mimics appear:** **about 15% of chests\u2026**'),
  emphasis: render('**bold** and __bold2__ and *italic* and _italic2_ and ***both*** and **a *b* c** and *x **y** z*.'),
  literals: render('snake_case_name user_review foo_bar_ _baz_qux 2 * 3 * 4 **unclosed *also unclosed \\*escaped\\*'),
  nested_lists: render([
    '- **Q1, how often mimics appear:** **about 15% of chests\u2026**',
    '  - Rare (~5%)',
    '  - Default (~15%)',
    '    - Sub-detail A',
    '- **Q2, mimic telegraph:**',
    '  1. Subtle shimmer',
    '  2. Distinct audio cue',
  ].join('\n')),
  ordered_with_code_and_blanks: render([
    '1. Run this command:',
    '   ```bash',
    '   switchyard status',
    '     --verbose',
    '   ```',
    '',
    '2. Confirm the output.',
  ].join('\n')),
  ordered_start_and_interruption: render([
    'Released on Dec',
    '19. Fixed display.',
    '',
    '3. Third item',
    '4. Fourth item',
    '',
    'Steps:',
    '1. Interrupts paragraph',
    '2. Second step',
  ].join('\n')),
  list_continuation: render([
    '- First line of item',
    '  second line of item',
    '',
    '  second paragraph of item',
    '- Next item',
  ].join('\n')),
  code_blocks: render([
    'Inline `**not bold** [x](https://example.com) <b>raw</b>` and ``code with ` tick``.',
    '````markdown',
    '```',
    'inner **fence**',
    '```',
    '````',
  ].join('\n')),
  links: render([
    'Safe [canary report](https://example.com/wiki/Otto_(tenant)) and [**bold** `code`](http://example.com/a).',
    'Unsafe [js](javascript:alert(1)) [data](data:text/html,<b>x</b>) [vb](vbscript:x) [rel](/api) [proto](//evil.example) [space](https://example.com/a b) [half](https://example.com/half [<b>Otto</b>](https://example.com/ok).',
  ].join('\n')),
  links_paren_edge: render('[a]((foo[ok](https://example.com/ok) [one](https://example.com/1)[two](https://example.com/2))'),
  backtick_edge: render('\\` `code` and ``a ` b`` and `x \\` y`'),
  raw_html: render('<script>alert(1)</script> <img src=x onerror=alert(1)> <svg onload=alert(1)> <b>bold</b> <a href="javascript:alert(1)">click</a>'),
  ticket_refs_comment: render('See **SYRD-1029** and other:PGU-1 and PGU-404, not `SYRD-1029` or [SYRD-1029](https://example.com/SYRD-1029).\n```\nSYRD-1029\n```', { ticketLinks: true }),
  ticket_refs_uat: render('See **SYRD-1029** and PGU-1.', { ticketLinks: false }),
  unclosed_fence: render('Before\n```python\nprint("**raw**")\nx = 1'),
  list_switch: render('- bullet\n1. numbered\n- back'),
  deep_list: render(Array.from({ length: 25 }, (_, i) => '  '.repeat(i) + '- level ' + i).join('\n')),
};

// Measure process CPU time (ms) rather than wall-clock time so results do not depend on CPU contention (SYRD-1251).
function cpuMs(fn) {
  const start = process.cpuUsage();
  fn();
  const diff = process.cpuUsage(start);
  return (diff.user + diff.system) / 1000;
}

// Performance benchmarks: 3 MB log-style text + adversarial inputs must stay linear-time.
const logLine = '[new] 2026-11-07T16:01:02Z step 1: provisioning role app_1 in /usr/lib/switchyard/scripts/new_project_command.py ... ok\n';
const threeMb = logLine.repeat(Math.ceil(3_000_000 / logLine.length));
let bigRendered;
const tBig = cpuMs(() => { bigRendered = render(threeMb); });

const tAdv = cpuMs(() => {
  render('*a '.repeat(25000));
  render('a* '.repeat(25000));
  render('`'.repeat(25000));
  render('`a '.repeat(25000));
  render('[a](x'.repeat(25000));
  render('['.repeat(25000));
  const distinctBackticks = Array.from({ length: 400 }, (_, i) => '`'.repeat(i + 1) + 'x').join('');
  render(distinctBackticks);
});

// Audit F1 quadratic link-paren regression inputs (80-120 KB each; 6621ec9b takes >5 s each).
const linkAdvCases = {
  open_double_close: ['[a](('.repeat(5000) + ')', '[a](('.repeat(20000) + ')'],
  open_char_open_close: ['[a](b('.repeat(5000) + ')', '[a](b('.repeat(20000) + ')'],
  open_single_close: ['[a]('.repeat(5000) + ')', '[a]('.repeat(20000) + ')'],
  balanced_nested: ['[a]('.repeat(5000) + ')'.repeat(5000), '[a]('.repeat(20000) + ')'.repeat(20000)],
  interleaved_pairs: ['[a](()'.repeat(5000) + ')', '[a](()'.repeat(20000) + ')'],
};
const linkAdvMs = {};
for (const [name, [small, large]] of Object.entries(linkAdvCases)) {
  linkAdvMs[name] = {
    small: cpuMs(() => render(small, { ticketLinks: true })),
    large: cpuMs(() => render(large, { ticketLinks: true })),
  };
}

// Audit F3 closed code-span regression inputs (quadratic without monotonic bucket cursor).
// Compare 1x vs 4x length in the same run using CPU time so linear scaling is load-independent (SYRD-1251).
const backtickAdvCases = {
  closed_single: ['`a` '.repeat(30000), '`a` '.repeat(120000)],
  closed_mixed: ['`a` ``b`` '.repeat(25000), '`a` ``b`` '.repeat(100000)],
};
const backtickAdvMs = {};
for (const [name, [small, large]] of Object.entries(backtickAdvCases)) {
  backtickAdvMs[name] = {
    small: cpuMs(() => render(small)),
    large: cpuMs(() => render(large)),
  };
}

console.log(JSON.stringify({
  cases,
  perf: { bigLen: threeMb.length, bigBlocks: bigRendered.length, tBig, tAdv, linkAdvMs, backtickAdvMs },
}));
'''


def run_harness() -> dict:
    with tempfile.TemporaryDirectory(prefix="syrd1029-md.") as tmp:
        p_pat = Path(tmp) / "pattern.js"
        p_lnk = Path(tmp) / "links.js"
        p_md = Path(tmp) / "markdown.js"
        p_har = Path(tmp) / "harness.js"
        p_pat.write_text(core.SCRIPT_CORE.splitlines()[0].strip(), encoding="utf-8")
        p_lnk.write_text(links.SCRIPT_TICKET_LINKS, encoding="utf-8")
        p_md.write_text(md.SCRIPT_MARKDOWN, encoding="utf-8")
        p_har.write_text(HARNESS, encoding="utf-8")
        proc = subprocess.run(
            ["node", str(p_har), str(p_pat), str(p_lnk), str(p_md)],
            capture_output=True, text=True, check=True, timeout=60,
        )
    return json.loads(proc.stdout)


def all_tags(nodes: list) -> set[str]:
    tags: set[str] = set()
    for node in nodes:
        if isinstance(node, dict):
            tags.add(node["tag"])
            tags.update(all_tags(node.get("children", [])))
    return tags


def max_list_depth(nodes: list, depth: int = 0) -> int:
    best = depth
    for node in nodes:
        if isinstance(node, dict):
            next_depth = depth + 1 if node["tag"] in ("ul", "ol") else depth
            best = max(best, next_depth, max_list_depth(node.get("children", []), next_depth))
    return best


def main() -> int:
    check("innerHTML" not in md.SCRIPT_MARKDOWN, "SCRIPT_MARKDOWN never uses innerHTML")
    check("function renderSafeMarkdown(" in frontend.HTML, "frontend.HTML includes renderSafeMarkdown")
    check(".md-content ul" in frontend.HTML, "frontend.HTML includes STYLE_MARKDOWN")
    check(shutil.which("node") is not None, "node is required for JS unit checks")

    out = run_harness()
    c = out["cases"]

    check(c["empty"] == [[], [], []], f"empty inputs produce empty fragment: {c['empty']}")

    # Exact SYRD-1029 mimic question case
    check(c["mimic"] == [{
        "tag": "p",
        "children": [
            {"tag": "strong", "children": [["text", "Q1, how often mimics appear:"]]},
            ["text", " "],
            {"tag": "strong", "children": [["text", "about 15% of chests\u2026"]]},
        ],
    }], f"SYRD-1029 mimic bold renders cleanly: {c['mimic']}")

    # Emphasis variants and nesting
    emph = c["emphasis"][0]["children"]
    check(emph == [
        {"tag": "strong", "children": [["text", "bold"]]},
        ["text", " and "],
        {"tag": "strong", "children": [["text", "bold2"]]},
        ["text", " and "],
        {"tag": "em", "children": [["text", "italic"]]},
        ["text", " and "],
        {"tag": "em", "children": [["text", "italic2"]]},
        ["text", " and "],
        {"tag": "em", "children": [{"tag": "strong", "children": [["text", "both"]]}]},
        ["text", " and "],
        {"tag": "strong", "children": [["text", "a "], {"tag": "em", "children": [["text", "b"]]}, ["text", " c"]]},
        ["text", " and "],
        {"tag": "em", "children": [["text", "x "], {"tag": "strong", "children": [["text", "y"]]}, ["text", " z"]]},
        ["text", "."],
    ], f"bold/italic nesting: {emph}")

    # snake_case, math, unclosed delimiters, backslash escapes
    check(c["literals"] == [{
        "tag": "p",
        "children": [["text", "snake_case_name user_review foo_bar_ _baz_qux 2 * 3 * 4 **unclosed *also unclosed *escaped*"]],
    }], f"literals stay literal and coalesce into one text node: {c['literals']}")

    # Nested unordered + ordered lists
    nl = c["nested_lists"]
    check(len(nl) == 1 and nl[0]["tag"] == "ul" and len(nl[0]["children"]) == 2, f"outer ul has 2 items: {nl}")
    q1_li, q2_li = nl[0]["children"]
    q1_sub = q1_li["children"][-1]
    check(q1_sub["tag"] == "ul" and len(q1_sub["children"]) == 2, f"Q1 nested ul: {q1_sub}")
    q1_deep = q1_sub["children"][1]["children"][-1]
    check(q1_deep == {"tag": "ul", "children": [{"tag": "li", "children": [["text", "Sub-detail A"]]}]},
          f"3-level nesting works: {q1_deep}")
    q2_sub = q2_li["children"][-1]
    check(q2_sub["tag"] == "ol" and [li["children"] for li in q2_sub["children"]] == [
        [["text", "Subtle shimmer"]], [["text", "Distinct audio cue"]]
    ], f"ordered list nested inside unordered list: {q2_sub}")

    # Ordered list with indented fenced code block and blank line keeps single <ol>
    oc = c["ordered_with_code_and_blanks"]
    check(len(oc) == 1 and oc[0]["tag"] == "ol" and len(oc[0]["children"]) == 2,
          f"indented code + blank line keeps single <ol>: {oc}")
    step1_code = oc[0]["children"][0]["children"][1]
    check(step1_code["className"] == "uat-code-block"
          and step1_code["children"][0]["children"][0]["text"] == "switchyard status\n  --verbose",
          f"indented code strips list indent and preserves relative indent: {step1_code}")

    # Paragraph interruption and start attribute
    osi = c["ordered_start_and_interruption"]
    check([b["tag"] for b in osi] == ["p", "ol", "p", "ol"], f"paragraph interruption rules: {osi}")
    check(osi[0]["children"] == [["text", "Released on Dec\n19. Fixed display."]],
          f"non-1 ordered marker does not interrupt paragraph: {osi[0]}")
    check(osi[1].get("start") == 3 and len(osi[1]["children"]) == 2, f"<ol start=3>: {osi[1]}")
    check("start" not in osi[3] and len(osi[3]["children"]) == 2, f"1. interrupts paragraph: {osi[3]}")

    # Indented list item continuations
    lc = c["list_continuation"]
    check(len(lc) == 1 and lc[0]["tag"] == "ul" and len(lc[0]["children"]) == 2, f"continuation stays in ul: {lc}")
    check(lc[0]["children"][0]["children"] == [
        ["text", "First line of item"],
        ["text", "\n"],
        ["text", "second line of item"],
        ["text", "\n\n"],
        ["text", "second paragraph of item"],
    ], f"continuation text inside li: {lc[0]['children'][0]}")

    # Inline code + 4-backtick fenced code
    cb = c["code_blocks"]
    check(len(cb) == 2 and cb[0]["tag"] == "p" and cb[1]["className"] == "uat-code-block", f"code blocks: {cb}")
    check(cb[0]["children"] == [
        ["text", "Inline "],
        {"tag": "code", "text": "**not bold** [x](https://example.com) <b>raw</b>"},
        ["text", " and "],
        {"tag": "code", "text": "code with ` tick"},
        ["text", "."],
    ], f"inline code keeps markdown and html literal: {cb[0]}")
    check(cb[1]["children"][0]["children"][0]["text"] == "```\ninner **fence**\n```",
          f"4-backtick fence preserves inner triple backticks: {cb[1]}")

    # Safe vs unsafe links
    lk = c["links"]
    anchors = [n for n in lk[0]["children"] if isinstance(n, dict) and n["tag"] == "a"]
    check(len(anchors) == 3, f"exactly 3 safe anchors across both lines: {anchors}")
    check(anchors[0]["attrs"]["href"] == "https://example.com/wiki/Otto_(tenant)"
          and anchors[0]["target"] == "_blank" and anchors[0]["rel"] == "noopener noreferrer",
          f"balanced parens anchor: {anchors[0]}")
    check(anchors[1]["attrs"]["href"] == "http://example.com/a" and anchors[1]["children"] == [
        {"tag": "strong", "children": [["text", "bold"]]},
        ["text", " "],
        {"tag": "code", "text": "code"},
    ], f"formatted link label: {anchors[1]}")
    check(anchors[2]["attrs"]["href"] == "https://example.com/ok"
          and anchors[2]["children"] == [["text", "<b>Otto</b>"]],
          f"HTML in link label stays literal text: {anchors[2]}")
    # Every unsafe link stays literal inside a single coalesced text node
    unsafe_text = lk[0]["children"][4][1]
    for inert in ("[js](javascript:alert(1))", "[data](data:text/html,<b>x</b>)", "[vb](vbscript:x)",
                  "[rel](/api)", "[proto](//evil.example)", "[space](https://example.com/a b)",
                  "[half](https://example.com/half "):
        check(inert in unsafe_text, f"unsafe link kept verbatim in single text node: {inert!r} not in {unsafe_text!r}")

    # Adjacent safe links and safe link after unmatched '(' in same non-whitespace run
    lpe = c["links_paren_edge"]
    lpe_anchors = [n for n in lpe[0]["children"] if isinstance(n, dict) and n["tag"] == "a"]
    check([(a["attrs"]["href"], a["children"]) for a in lpe_anchors] == [
        ("https://example.com/ok", [["text", "ok"]]),
        ("https://example.com/1", [["text", "one"]]),
        ("https://example.com/2", [["text", "two"]]),
    ], f"paren-matched safe links in same run and adjacent links: {lpe}")

    # Backtick edge cases: escaped backtick before real span, multi-backtick, backslash inside code
    bte = c["backtick_edge"]
    check(bte == [{
        "tag": "p",
        "children": [
            ["text", "` "],
            {"tag": "code", "text": "code"},
            ["text", " and "],
            {"tag": "code", "text": "a ` b"},
            ["text", " and "],
            {"tag": "code", "text": "x \\"},
            ["text", " y`"],
        ],
    }], f"backtick edge cases: {bte}")

    # Zero raw HTML elements
    check(all_tags(c["raw_html"]) == {"p"}, f"raw HTML creates zero HTML elements: {c['raw_html']}")
    check(c["raw_html"][0]["children"] == [[
        "text",
        '<script>alert(1)</script> <img src=x onerror=alert(1)> <svg onload=alert(1)> <b>bold</b> <a href="javascript:alert(1)">click</a>',
    ]], f"raw HTML preserved verbatim as text: {c['raw_html']}")

    # Ticket refs in comment mode vs UAT mode
    trc = c["ticket_refs_comment"]
    check(len(trc) == 2 and trc[0]["tag"] == "p" and trc[1]["className"] == "uat-code-block", f"comment blocks: {trc}")
    p_children = trc[0]["children"]
    # Inside <strong>, SYRD-1029 becomes a ticket-ref button
    check(p_children[1] == {
        "tag": "strong",
        "children": [{"tag": "button", "className": "ticket-ref", "text": "SYRD-1029"}],
    }, f"ticket ref linked inside bold in comment: {p_children[1]}")
    # Outside code/links, other:PGU-1 and PGU-404 become buttons; inside code and link they stay literal
    buttons = [n for n in p_children if isinstance(n, dict) and n["tag"] == "button"]
    check([b["text"] for b in buttons] == ["other:PGU-1", "PGU-404"] and buttons[1].get("disabled") is True,
          f"comment ticket-ref buttons: {buttons}")
    codes = [n for n in p_children if isinstance(n, dict) and n["tag"] == "code"]
    check(codes == [{"tag": "code", "text": "SYRD-1029"}], f"ticket ref stays literal in inline code: {codes}")
    c_links = [n for n in p_children if isinstance(n, dict) and n["tag"] == "a"]
    check(c_links == [{
        "tag": "a", "attrs": {"href": "https://example.com/SYRD-1029"},
        "target": "_blank", "rel": "noopener noreferrer",
        "children": [["text", "SYRD-1029"]],
    }], f"ticket ref inside link does not nest a button: {c_links}")
    check(trc[1]["children"][0]["children"][0]["text"] == "SYRD-1029",
          f"ticket ref stays literal in fenced code: {trc[1]}")

    # UAT mode: no ticket-ref buttons
    check("button" not in all_tags(c["ticket_refs_uat"]),
          f"UAT mode creates no ticket-ref buttons: {c['ticket_refs_uat']}")

    # Unclosed fence at EOF
    uf = c["unclosed_fence"]
    check(len(uf) == 2 and uf[1]["className"] == "uat-code-block"
          and uf[1]["children"][0]["children"][0]["text"] == 'print("**raw**")\nx = 1',
          f"unclosed fence stays safe code block: {uf}")

    # Switching list types at same indent
    ls = c["list_switch"]
    check([b["tag"] for b in ls] == ["ul", "ol", "ul"], f"sibling ul/ol/ul switch: {ls}")

    # Deep staircase list respects MD_MAX_LIST_DEPTH (16)
    check(max_list_depth(c["deep_list"]) == 16,
          f"staircase list capped at MD_MAX_LIST_DEPTH=16: {max_list_depth(c['deep_list'])}")

    # Performance checks (linear CPU-time scaling, including Audit F1 link-paren and F3 closed code-span cases)
    perf = out["perf"]
    check(perf["bigLen"] >= 3_000_000 and perf["bigBlocks"] == 1 and perf["tBig"] < 5000,
          f"3 MB text renders fast in one block: {perf}")
    check(perf["tAdv"] < 1500, f"adversarial delimiter/bracket/backtick inputs stay linear-time (<1500ms CPU): {perf}")
    for name, pair in perf["linkAdvMs"].items():
        ratio = pair["large"] / max(pair["small"], 10)
        check(ratio < 10.0,
              f"link-paren adversarial case {name} must scale linearly (4x length ratio {ratio:.2f}x < 10x): {perf['linkAdvMs']}")
    for name, pair in perf["backtickAdvMs"].items():
        # 4x length should stay well below quadratic (16x); comparing two lengths in one run is load-independent.
        ratio = pair["large"] / max(pair["small"], 10)
        check(ratio < 10.0,
              f"closed code-span case {name} must scale linearly (4x length ratio {ratio:.2f}x < 10x): {perf['backtickAdvMs']}")

    print(
        f"markdown_renderer_frontend_test: {CHECKS} checks ok "
        f"(3MB={perf['tBig']}ms, adv={perf['tAdv']}ms, linkAdv={perf['linkAdvMs']}, backtickAdv={perf['backtickAdvMs']})"
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
