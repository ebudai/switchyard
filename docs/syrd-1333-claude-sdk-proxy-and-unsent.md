# SYRD-1333: what a claude-sdk pane says when its proxy or its Claude Code fails

## A traceback on the pane

The key proxy had no `handle_error`, so `socketserver` printed a traceback to stderr, past the pane's own drawing, when
Claude Code reset a connection while the proxy read a request. A `ConnectionError` is now silent. Any other exception
that leaves a request is one redacted line: `LoopbackAuthProxy(on_fault=...)`, which the pane hands to its event loop so
that a proxy thread never draws. `zai_proxy` and `openrouter_proxy` run in a process whose stderr is `/dev/null`
(`pane_proxy._serve`), so they showed nothing before and show nothing now.

An upstream failure is as before: a 502 to Claude Code, which shows it.

## A line that was not sent

Claude Code that failed after a Ctrl-C, before it had the prompt, left the pane saying only `Interrupted`, or only the
error when the Ctrl-C came with the Enter. Both now say that the line was not sent, why, and then `Interrupted`. Without
a Ctrl-C it is the turn's error, as before.

The stop of such a line also ends with its turn. It waited up to 5 s for the line to be written, which a refused line
never is, and then interrupted whatever ran: the next prompt. Found by Audit; main did it too.

## Check

`tests/claude_sdk_proxy_fault_test.py` (loopback, no package) and `tests/claude_sdk_first_prompt_stop_test.py` (real
SDK). The latter now also kills Claude Code and stops the line sent while the pane connects again.
