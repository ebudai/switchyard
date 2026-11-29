# SYRD-938: `switchyard-bounded`'s output pins, the cut-plus-leftover status, and pipes with elevated commands

SYRD-926's Audit signed it off with five survivors: four pin gaps in SYRD-926 and one that was already there. The
behaviour was right for all but one, so this change is mostly pins in `tests/bounded_exec_output_test.py`.

## The pins

- **An odd limit** (`--output-limit 1001` over 200,000 bytes): 500 bytes of head and 500 of tail are kept. The marker
  and the stderr notice both say 199,000 omitted: the size less the bytes kept, not less the limit.
- **A negative limit** (`--output-limit -1`) is refused by argparse with exit 2, "-1 is not a byte count", and the
  command never runs.
- **Exactly the limit** (1000 bytes, limit 1000) is complete. There is no "[... 0 bytes omitted ...]", stderr holds only
  the verdict, and the exit status is 0. **One byte more** (1001) is cut: the marker and the notice say 1 omitted, and
  the exit status is 123.
- **stdin is /dev/null,** even when the caller's stdin is a pipe with data in it: the command reads `/dev/null` from
  `/proc/self/fd/0`, and `cat` prints nothing.

## Cut and left over: 125 wins, and the verdict names both

When a command exits 0, an output was cut, and processes are still there after cleanup, the exit status is **125**. That
is the leftover status, the more serious of the two: something may still be running. This was already the order in
`Result.exit_code`; it is now pinned.

**What changed is the verdict.** Before, it named only the leftover ("still present after cleanup: [...]"); only the
notice line above it said an output was cut. Now the verdict says why exit 0 became what it is:

```
switchyard-bounded: exit 0 after 1.5s; still present after cleanup: [4242]; processes were left over and output was cut, so this exits 125
```

A leftover alone now says "processes were left over, so this exits 125", and a cut alone keeps "output was cut, so this
exits 123". When the command itself failed, its status is kept and the verdict still ends with "; output was cut".

**The test stands in for the wrapper's `run()`,** with a `Result` that has a leftover pid. The test runs unprivileged,
and nothing an unprivileged test can start outlives SIGKILL to its group. Everything after `run()` (the exit status, the
notice and the verdict) is the real `main()`.

## Pipes with elevated commands

SYRD-926 lets a redirected output be inherited by the command. Audit pointed out the realistic case where that matters:
a command that elevates (pkexec, sudo, which is sapi's own use).
- The descendant runs as another user, so the wrapper's signals may not reach it, and it can outlive the wrapper.
- A pipe's reader (`| tail`) then waits until that process ends. With a file redirect nothing waits.

The module docstring and the board skill now say so in one sentence: when the command elevates, redirect to a file, not
a pipe.

## Evidence

**Main first.** The new pins ran against main's code (7d432e44).
- The odd limit, the negative limit, exactly the limit and one more, stdin, and 125 winning all pass there: they are
  pins.
- The verdict naming both fails there, because it is the one new behaviour.

**Mutants,** each killed by an assertion in the pins:
- OMITWRONG (`size - limit`);
- NEGOK (a negative limit accepted);
- UNDERCUT (`size < limit`);
- CUTBEATSLEFT (a cut checked before leftovers);
- STDINPASS (`stdin=DEVNULL` removed);
- three on the verdict's wording.
