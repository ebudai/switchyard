"""The board page's menu: a three-dot button in the header's top right corner (SYRD-1178).

The button opens a short list of entries; an entry opens the panel its `data-opens` names, under the button. Both are
native popovers, so Escape or a click elsewhere closes them and the keyboard returns to the button.

A new entry is one line in `MARKUP_BOARD_MENU`, and its panel beside the others. An entry starts hidden; its owner shows
it and calls `refreshBoardMenu()`. With no entry shown there is no button.
"""

from __future__ import annotations

from .frontend_script_project_completion import MARKUP_PROJECT_COMPLETION_PANEL

STYLE_BOARD_MENU = """    .board-menu { position: absolute; top: 8px; right: 12px; }
    .board-menu[hidden] { display: none; }
    /* Room only where the button is: the heading, and the two status lines beside it. Padding the whole header
       would wrap its controls once more on a phone and push the lanes down. */
    .topbar:has(.board-menu:not([hidden])) :is(h1, .paths > div:nth-child(-n+2)) { padding-right: 40px; }
    .board-menu-button {
      width: 34px;
      height: 34px;
      padding: 0;
      font-size: 18px;
      line-height: 1;
    }
    /* Only while open: a display of its own would show a closed popover. The script places it under the button. */
    .board-menu-list:popover-open {
      position: fixed;
      inset: auto;
      margin: 0;
      padding: 4px;
      display: grid;
      gap: 2px;
      border: 1px solid var(--border);
      border-radius: 8px;
      background: var(--panel);
      box-shadow: 0 12px 40px rgba(0, 0, 0, 0.5);
    }
    .board-menu-list button {
      border-color: transparent;
      background: transparent;
      text-align: left;
      font-size: 13px;
      white-space: nowrap;
    }
    .board-menu-list button[hidden] { display: none; }
    .board-menu-list button:hover, .board-menu-list button:focus-visible { background: var(--panel-2); }
    @media (max-width: 900px) {
      .topbar { position: relative; }  /* It stops being sticky here, and the button is still placed against it. */
      .board-menu-button { width: 40px; height: 40px; }
      .board-menu-list button { min-height: 40px; }
    }
"""

SCRIPT_BOARD_MENU = """    function refreshBoardMenu() {
      const menu = document.getElementById('boardMenu');
      if (menu) menu.hidden = !menu.querySelector('[data-opens]:not([hidden])');
    }

    function setupBoardMenu() {
      const menu = document.getElementById('boardMenu');
      if (!menu) return;
      const button = menu.querySelector('.board-menu-button');
      const list = document.getElementById('boardMenuList');
      menu.querySelectorAll('[popover]').forEach((popup) => popup.addEventListener('beforetoggle', (event) => {
        if (event.newState !== 'open') return;
        const at = button.getBoundingClientRect();
        popup.style.top = `${at.bottom + 4}px`;
        popup.style.right = `${document.documentElement.clientWidth - at.right}px`;
        popup.style.maxHeight = `calc(100vh - ${at.bottom + 12}px)`;
      }));
      list.querySelectorAll('[data-opens]').forEach((entry) => entry.addEventListener('click', () => {
        list.hidePopover();  // Gives the keyboard back to the button, where Escape in the panel returns it.
        document.getElementById(entry.dataset.opens).showPopover();
      }));
    }
    setupBoardMenu();
"""

MARKUP_BOARD_MENU = """        <div id="boardMenu" class="board-menu" hidden>
          <button type="button" class="board-menu-button" popovertarget="boardMenuList" aria-label="Board menu" title="Board menu">&#8942;</button>
          <div id="boardMenuList" class="board-menu-list" popover>
            <button type="button" data-opens="projectCompletionPanel" aria-haspopup="dialog" hidden>Project completion&hellip;</button>
          </div>
""" + MARKUP_PROJECT_COMPLETION_PANEL + """        </div>
"""
