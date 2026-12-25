# Two test gaps left by the check of root's program starts (SYRD-1160)

SYRD-1143 left two things that no suite checked. Neither was a fault: only the tests change here.

## The rule the new release carries

`install_from` writes the sudo rule of the release that is about to become current, and its own only where that release
carries none. In the test both releases carried the same rule, so writing the running release's always looked the same.

`tests/root_program_starts_test.py` now gives release "b" another first line in its rule. The release that runs
`install-shared-release` is "a" throughout. Changing to "b", running it again on "b" and rolling back to "b" must leave
b's rule; changing to "c", which carries none, must leave a's.

## Four shapes the guard did not see

`tests/root_program_starts_guard_test.py` now sees all four, rather than naming them as unseen:

- **`os.environ` under another name** (`e = os.environ`, also through a second name or `x or os.environ`): a changed
  item, `update`, `setdefault` and `|=`. A copy (`dict(os.environ)`) is not the process's environment and is not listed.
- **A word put at the front of a command** (`argv[0] = x`, `argv[:0] = [...]`, any slice that starts at the front):
  followed like the command's first word. It is added to what the command was already known by, never put in its place,
  so a parameter's callers and a name the guard does not know are still listed.

Nothing under `scripts/` is newly listed.

Still not seen, and said in the suite's docstring: `os.environ` under a name taken apart from a tuple, kept on an object
or handed to a function; and a word put at the front of such a command, or by a computed index.
