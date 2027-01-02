"""How a browser suite waits, and how it forces a slow computer's order without loading one (SYRD-1336).

A suite waits for the thing it is about to check, not for a moment in which it is usually there. The limit on such a
wait is `HANG_GUARD_SECONDS`: it ends a run that would never end, and says nothing about how quick the page is.

`late` makes one of the page's requests late, so that a suite which looks once, or gives up sooner, is red on every run
rather than on a slow day. The delay is taken in the page, around its own `fetch`: a route handler that sleeps does so
inside whatever Playwright call is under way (a `goto`, a `click`), so the wait after it starts with its limit unspent.
"""

from __future__ import annotations

import json
import time
from collections.abc import Callable
from typing import Any

#: A hang guard only: no step of a browser suite is expected to come near it, however loaded the computer is.
HANG_GUARD_SECONDS = 120.0
HANG_GUARD_MS = int(HANG_GUARD_SECONDS * 1000)

#: Longer than the 5 s and 10 s limits the suites had, for a forced answer that must outlast them.
PAST_FIVE_SECONDS = 6.0
PAST_TEN_SECONDS = 11.0

#: A page with this has no event stream, so it is redrawn only when the suite asks and after its own writes. A redraw
#: that lands between a click's press and release loses the click (seen in SYRD-1336, a fault of the page itself), and
#: one the suite did not ask for lands there now and then on a loaded computer.
NO_LIVE_UPDATES = "window.EventSource = class { addEventListener() {} close() {} };"


LATE_FETCH = """(() => {
  const path = __PATH__;
  const send = window.fetch;
  window.fetch = async (...args) => {
    const url = String((args[0] && args[0].url) || args[0]).split('?')[0];
    if (url.includes(path) && !sessionStorage.getItem(`late:${path}`)) {
      sessionStorage.setItem(`late:${path}`, '1');
      await new Promise((done) => setTimeout(done, __MS__));
    }
    return send.apply(window, args);
  };
})();"""


def late(page: Any, path: str, seconds: float, *, next_document: bool = False) -> None:
    """Send the page's next request whose path holds `path` only after `seconds`, whether this document makes it or one
    loaded from now on; any later one is not delayed. With `next_document`, only a document loaded from now on is slow:
    this one, about to be left, may still have a request of its own to make."""
    script = LATE_FETCH.replace("__PATH__", json.dumps(path)).replace("__MS__", str(int(seconds * 1000)))
    page.add_init_script(script)
    if not next_document:
        page.evaluate(script)


def traffic(page: Any) -> Callable[[], None]:
    """Watch `page`'s writes and board loads from now on; the function given back waits until none is out and the page
    is drawn with the last of them. Call this before the page loads."""
    out: set = set()
    page.on("request", lambda request: out.add(request)
            if request.method == "POST" or request.url.endswith("/api/board") else None)
    page.on("requestfinished", out.discard)
    page.on("requestfailed", out.discard)

    def done() -> None:
        until(page, lambda: not out and page.evaluate("() => !state.loadInFlight && !state.loadQueued"),
              lambda: f"still out: {[request.url for request in out]}")

    return done


def until(page: Any, ready: Callable[[], object], what: Callable[[], str] | str) -> None:
    """Wait for `ready()` to be true, keeping the page's events coming in; `what` says what was seen if it never is."""
    end = time.monotonic() + HANG_GUARD_SECONDS
    while not ready():
        if time.monotonic() >= end:
            raise AssertionError(what if isinstance(what, str) else what())
        page.wait_for_timeout(50)
