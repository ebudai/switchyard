# Running the tests

```
scripts/ticket-board-test-suite
```

That is the documented invocation, and it is the one to use for anything
broader than a single module. It runs each suite in its own process, strips the
live board and pane environment so a test cannot reach the running tenant, and
puts every suite on a bus that reaches no systemd user manager.

A single module can be run directly:

```
python3 tests/<name>_test.py
```

Direct runs get the same bus isolation, because the shared test modules apply it
when they are imported. A module that reaches tmux without importing one of them
must call it itself, before its first tmux start: importing
`tmux_bus_isolation` applies nothing. `tests/tmux_user_bus_isolation_test.py`
enforces that across the repository, reading the module's top-level statements
and the functions of its own that they call, in the order they run.

## A cold sweep

A ticket runs the suites that name what it changed (the whole suite only when its test tier is `full`):

```
python3 tests/sweep.py --affected --against HEAD^
```

The full sweep on main, which covers several tickets at once, is the Director's, once per batch of tickets and
before a release (the Director guide's "Testing in batches"):

```
python3 tests/sweep.py --since <the last commit a full sweep passed>
```

A test batch that a program runs (the Director guide's "A program runs the batches") starts `tests/sweep_batch.py`
instead: the same sweep, and after it the suites it could not run in a job, those that need a role pane in a tmux server
of their own and those that need root as root of a user namespace. `python3 tests/sweep_batch.py SUITE` is one suite, run
the way it needs. `sweep.py --report FILE` is where it reads what came of each suite.

General invocation:

```
python3 tests/sweep.py [--root TREE] [--out DIR] [--jobs N] [--against COMMIT] [--no-base-cache] [--record] (--all | <suite>...)
```

### Only what a change touches

`--affected --against COMMIT` compares the working tree, uncommitted and new
files included, with `COMMIT`, picks the suites that name what changed, prints
why it took each, how many of all they are and about how long they need, and
runs them as `--against` does. `--list` stops after the pick. A suite is taken
when:

- it is changed or new;
- it imports or names a changed file, itself or through a test helper of its
  own: as a module (also in code it hands to a Python of its own, by a name it
  passes to a loader, or as the package of a module it imports), as a path, as
  the last part of a path it builds, as a line of a shell script (a path below a
  variable included), by a folder that holds only data (migrations, fixtures,
  skills), or by copying a folder of the program. Another suite it borrows a rig
  from is not a helper of its own: what only that suite names does not count;
- it is a guard: it finds files of the checkout by listing them, a test helper
  of its own lists the program (`scripts/` or the root) or asks git for the
  files (both read from the source), it scans with a `*_lint_test`'s scan, or it
  is a `*_lint_test`.

**A suite that only opens or reaches a changed file is left to the next batch**
(SYRD-1233). One line counts them: "N more suites only open these files; the
next batch runs them". `--wide` takes them too. They are:

- what the last recorded full sweep saw open a changed file;
- or, where there is no record for a suite, anything it or a test helper of its
  own imports or names leads to a changed file, through the helpers or the
  program, or a record that cannot be used saw it open one.

**A file that only a test helper names does not take a suite whose record never
saw it opened** (SYRD-1241). A helper that writes a stand-in `docs/onboarding`
folder names every guide, and opens none. The suite is not counted either. What
the suite names itself takes it whatever the record says, and so does a helper's
naming where there is no usable record, or where the file was added or removed by
the change or since the record.

Nearly every suite starts the board or the launcher, which open most of the
program whatever the suite checks, so `--wide` is usually most of the suites. So
a suite the short pick leaves out can still be broken by the change: the batch
finds it, and it comes back as a new ticket.

**A changed file that no suite but a guard imports or names** (files under
`docs/` and `tests/` aside), or whose only namers a record has cleared, would
leave nothing that runs what it does. Of the suites that open or reach it,
`--affected` then takes those that open the fewest other files of its kind (same
folder and suffix), up to 20 for a file and 40 in all, and says so. Where it adds
none because those that open it already run for another change, it says that.

The short pick is still long for a file that very many suites name, such as
`schema.sql` or `notify_listener.py`.

Records serve `--wide`, the file nothing names, and what only a helper names.
`--since`, and `--record` with any other run, keep what each passing suite opened
(watched by inotify, each suite in a checkout of its own), in
`~/.cache/switchyard/sweep-reads.json`; they need a committed tree. A failing
run keeps nothing, so the suite's earlier record stands.

A record says what a suite did at its commit, so it counts for less as that
commit ages. It cannot clear a suite, though it can still take one:

- for a suite that has changed since, or one of whose test helpers has;
- for a suite that clones the checkout or runs the installer: those run a copy
  taken out of git, which the watch does not see;
- where its commit is not in this repository.

A usable record also does not clear a suite that opened a program file which has since
changed to import or name a changed file, or has since come to use a file the
suite did not open that leads to one.

`--affected` does not replace the full sweep: what a suite does with a changed
file is only found by running it. A ticket whose test tier is `full` runs
everything (`--all --against`).

### Who broke it

`--since COMMIT` runs everything (`--all --against COMMIT --record`). Then each
suite that is **broken here** or **new here** is run alone on commits between
`COMMIT` and `HEAD`, halving the range each time, and the commit found is run
once more. The summary ends with a line for each:

```
sweep: <suite> was broken by <commit> <subject>
```

A suite that fails and then passes on that commit is reported as `no commit for
certain`. `COMMIT` has to be behind `HEAD`; on a merge it follows first parents.

### How a run goes

**One large sweep at a time** (SYRD-1112). A run of 100 suites or more takes the
host's turn, a lock on `/tmp/switchyard-sweep.turn` that the kernel drops when
its holder ends or is killed. Others wait in line, first come, first served
(SYRD-1186), each printing its place and whom it waits for; there is no time
limit on the wait, and a waiter that died or was killed is passed over. A sweep
of a tree from before the line still takes turns with these, never at the same
time, but it does not queue: it can get in ahead of its place.

**Do not put a time limit around a sweep**: no `timeout`, and no
`switchyard-bounded`. Either one counts the wait, and can end the sweep before it
has run one suite. A sweep already ends a hanging suite by itself (`--timeout`,
per suite), and while it waits it keeps its own declaration standing, so the wait
is not reported as a stuck command. Smaller runs do not wait.

Without `--jobs`, the sweep that holds the turn uses three quarters of the cores
(24 of 32). A smaller run chooses from the core count and the current 1-minute
load (about 16 alone on a 32-core host, flooring at 8 under load). Either way the
count is printed and the board budget declared from it. `--jobs N` overrides it.

Suites start longest first, by the time each took when last run, kept in
`~/.cache/switchyard/sweep-times.json`. A suite with no recorded time is ordered
as a 60 s one: after the long suites, before the short ones.

`--all` runs every `tests/*_test.py` and `tests/*_test.sh` in one pool, keeping
load-sensitive retries. Suites that only make sense when named explicitly (such
as `vm_kit_test`, which boots a real KVM VM) are excluded by a declared reason
in `tests/sweep_requirements.py` (`EXPLICIT_ONLY`), and the summary prints each
exclusion; naming one on the command line still runs it.

`--against <commit>` compares only the red suites against clean temporary git
worktrees of `<commit>`, then removes them (including after an interrupted run).
The comparison starts while the first pass is still running: each red suite's
base run joins the same queue as soon as the suite turns red. A suite that
passes on `<commit>` is rerun here in that queue too; a pass settles it. Only a
suite that is still failing then, one whose two failure lines differ, and a
load-sensitive one are run again alone, at the end. Each red suite is reported as
one of:

- **broken here**: passes on `<commit>`, fails here twice (a suite is rerun
  alone here to confirm), or fails here twice with a different final output line
  than on `<commit>` (after stripping paths, hashes and numbers, and ignoring
  the trailing `test boundary: LIVE DRIFT` report, with both lines printed in the
  summary);
- **also red there**: fails on `<commit>` with the same normalized final output
  line (note: two distinct failures that both end in a bare generic line such as
  `AssertionError` still compare equal);
- **new here**: the suite does not exist on `<commit>` and fails here twice;
- **passed on rerun**: fails in the initial pool and passes when rerun alone
  here. If a suite's own checks pass and only a `LIVE DRIFT` block makes it red
  even on rerun, the summary lists it as **drift only (checks passed)** instead
  of calling it broken; check the suite's log to confirm the drift came from
  another pane rather than the suite itself;
- **could not run here**: needs what only a pane gives (below), or fails and declares a host/pane capability in
  `tests/sweep_requirements.py` (`REQUIRES`) whose once-per-run probe in
  `tests/sweep.py` (`REQUIREMENT_PROBES`, e.g. `a second uid in a user
  namespace` or `root`) reported that capability missing in this pane. Listed
  with its requirement in its own `sweep: could not run here (N):` block, never
  counted as **also red there**, and does not change the exit status (so Audit
  knows what to run itself). Decided strictly from the declared requirement and
  the probe, never by matching failure text.

Two needs are met in a role pane and not in a sweep run outside one (a batch
run as a `systemd-run --user` unit, say), so a suite declaring one is **not run** where it is missing
(`tests/sweep_needs.py`), with or without `--against`:

- **a role pane above the run**: a tmux server is an ancestor of the sweep
  (`ticket_board_deploy_smoke_boundary_test`);
- **a cpu controller on its cgroup**: the sweep's own cgroup has a `cpu.max`
  (`project_vm_test`, whose other cases are not run either).

Each prints `<suite> NOT RUN could not run here: <need>`, appears under **could
not run here**, is not counted red, and leaves the exit status alone. The sweep
ends with the command that runs those suites from a role pane, naming the same
tree and `--against` commit. Whoever runs a batch that way runs that command
too: until then those suites have not been tested.

With `--against`, the command exits non-zero only when at least one suite is
**broken here** or **new here**. The summary at the end is compact enough to
paste into a ticket handover and names the commit, tree, base, suite counts,
exclusions, classified red suites, and how many base results were reused.

`--against` saves each base-checkout suite result and its log in the account's
cache directory (`$XDG_CACHE_HOME/switchyard/sweep-base-cache`, defaulting to
`~/.cache/switchyard/sweep-base-cache`), keyed by the base commit's tree, the
suite, where it ran (`sandbox` or `host`), `--timeout`, `tests/sweep.py`,
`tests/sweep_requirements.py`, the Python version, and the account. Interrupted
and drift-only results are never saved. A red base result (`FAIL` or `TIMEOUT`)
is saved, and settles **also red there**, only when two base runs have shown the
same normalized failure line (so a one-off load flake or timeout is never taken
for a fact). The second run is left out when an earlier saved result of the
suite, on this or an earlier base tree, already failed with that line.
Writes are atomic so concurrent sweeps do not corrupt entries, and old base
trees are pruned automatically. A saved result settles **also red there** only
when its normalized failure line matches the candidate's; when the failure line
differs or a saved result would make a suite **broken here**, the sweep reruns
that suite on the base checkout first. Pass `--no-base-cache` to ignore saved
base results and rerun every red suite on the base.

A result saved for an earlier commit of the base is reused for a later one only
when everything changed between them is under `tests/` or `docs/`, and the run
that produced it was watched (inotify) to open none of the changed files. An
added or removed file also rules reuse out when a program the run read names it,
or lists files and the run listed its folder; a change at all does when the run
used git on its checkout and a program it read asks git for file contents or
history. The programs read are those anywhere in the checkout, `scripts/`
included. In doubt,
or where the watch is not available, the base runs again. The summary says how
many reused results came from an earlier commit.

Each suite runs cold, from nothing of your pane: in a bwrap sandbox, with no
network, a private `/tmp` and `/run`, a disposable HOME and `env -i`. Some suites need what only the host
gives: user namespaces of their own, ids outside a sandbox's map, root-owned
host files, the system bus, a browser, writable git worktree metadata, or KVM and the network (`vm_kit_test`,
which boots a real VM). `tests/sweep_requirements.py` declares
those in `HOST_ONLY`, with the reason, and the sweep runs them on the host instead, still cold.
Capabilities that even the host/pane running the sweep may lack (such as
mapping a second uid into a user namespace, or running as root) are declared in
`REQUIRES` in `tests/sweep_requirements.py` and probed once per run by
`tests/sweep.py`.
It gives a suite that calls `live_boundary.isolate()` first no HOME, so the
suite builds its own disposable root, and the live pane's two store names, so
its sentinel tolerates that pane's own hooks. Run the sweep from the pane with
`TICKET_BOARD_PANE_SESSION_DIR` and `TICKET_BOARD_PANE_STATE_DIR` in its
environment: under a bare `env -i` the sentinel cannot tell that pane's own
writes from the suite's, and fails the run as LIVE DRIFT.

"First" is read from the suite's syntax, and closed (`live_boundary.isolates_first`,
SYRD-820 and SYRD-824). Before a module-level `live_boundary.isolate()` call a suite
may only import the standard library and `live_boundary` itself (not renamed),
assign fresh names from literals and a short list of calls (`str`, `int`, `len`,
`Path`, a path's `resolve`/`joinpath`, `sys.path.insert`/`append`, `os.environ`
and `os.getenv` reads, `os.path` joins), and wrap those in `if` or `for`.
Anything else counts as running first, so the suite is not an isolating one:
any other call (`exec`, `runpy`, `importlib`'s spec loading included), an
import beyond the standard library, a `def` or `class`, and a rebinding of an
import or of `live_boundary`. A suite `ISOLATES_IN_MAIN` declares, with its
reason, counts too. A mention in a comment or a function body does not.

Every other suite gets a disposable HOME, and the temporary directory is one
other accounts can traverse. A suite
measured as load-sensitive is retried once, alone, and reported as passing on
retry. The sweep never runs as root (SYRD-815).

Declare a suite there only for a reason the sandbox cannot give, measured.
Twenty suites were red in every sandboxed sweep for these reasons alone, and so
guarded nothing (SYRD-806).

## A release in a disposable VM

`tests/vm_kit/` boots a throwaway KVM VM and uses a candidate the way production
does: the real `./install`, a tenant from `switchyard new` (offline, on a stand-in
Codex that runs only in the kit's VMs), the real board and listener. Audit, and
the Director at Final Sign-Off, run it for a change to installation, upgrades,
project provisioning or a database migration (Audit also does for a risk it names
that only an installed host would show). Other work is installed once per batch
of tickets, on main (the Director guide's "Testing in batches"):

```
tests/vm_kit/vm_kit.py check --commit <candidate> --keep-logs <dir>
```

A change to how projects move into their own VMs and back, and each batch check, also runs
`tests/vm_kit/vm_kit.py check-move --commit <candidate> --keep-logs <dir>`.

Every VM is powered off at the end and proved gone. `tests/vm_kit/vm_kit.py --help`
lists the commands for a VM of your own; [the review VM](syrd-857-test-vm.md) is
the procedure and why it is safe.

## Why the bus matters

tmux built with systemd support asks the **user** systemd manager to place every
pane in its own transient scope, so systemd-oomd can isolate it:

```
org.freedesktop.systemd1.Manager.StartTransientUnit
tmux-spawn-<uuid>.scope        "Started tmux child pane"
```

That is correct in production and nothing here changes it. It is not correct in
a test process, which inherits the tenant's `DBUS_SESSION_BUS_ADDRESS` and
`XDG_RUNTIME_DIR` and therefore aims those calls at the tenant's own manager --
however temporary the test's tmux session names and sockets are. An isolated
socket is not isolation: the socket decides which tmux *server* the panes belong
to, and the bus decides which *manager* is asked to account for them.

SYRD-54 found the tenant's user manager wedged in a userspace spin, 94-97% of a
core, after recording 1,255 `Started tmux child pane` scopes -- 161 of them in
the nine minutes of two sequential sweeps of 101 modules. It stopped journaling
after the last one and never serviced `systemctl --user` again.

## How the isolation works

`tests/tmux_bus_isolation.py` fails closed rather than unsetting. libdbus
autolaunches a bus when `DBUS_SESSION_BUS_ADDRESS` is absent, and
`sd_bus_open_user` falls back to `$XDG_RUNTIME_DIR/bus`, so an unset variable is
not an absent bus. Both are pointed inside a private directory, at a socket that
is deliberately never created. tmux reports `StartTransientUnit call failed` at
its own debug level and starts the pane anyway.

The directory itself is created, because tmux and others fall back to
`XDG_RUNTIME_DIR` for their own sockets and one that does not exist produces
failures unrelated to what is being tested.

A test that genuinely needs a user manager must bring its own -- a fake, or a
disposable manager it starts and stops itself. `replaced_bus_address()` returns
the address the isolation replaced, for a test that has to find it.

## Version boundary

Measured on this host: **tmux 3.7c**, linked against `libsystemd.so.0`, makes
exactly one user-bus call per pane -- four panes, four connections to a
stand-in bus. The scope name is `tmux-spawn-<uuid>.scope`.

A tmux built without systemd support makes none. The isolation then changes
nothing at all, because an unreachable bus address a process never opens costs
it nothing, so there is no version test and nothing to keep in step. The
regression measures both directions and says so rather than assuming: if the
count with a reachable bus is zero, it reports reduced coverage instead of
failing.

## Fixture processes that cannot outlive the test

A suite that starts processes of its own (a fake tmux server, a provider, the commands a provider runs, a daemon in a
session of its own) owns them with `tests/fixture_processes.py` (SYRD-681). A session of its own is often the point
of such a fixture, and it is also why a timeout's TERM to the test's process group never reaches it. On 2026-10-25 a
`while :; do :; done # stale-616` from SYRD-616's suite spun one core for 25 hours, reparented into the user
session.

```python
with tempfile.TemporaryDirectory() as own:
    with fixture_processes.owned(own) as run:
        ...                                    # start processes with run.popen(...), fixture scripts with
                                               # fixture_processes.DIE_WITH_PARENT, TMUX_SERVER, PROVIDER
    left = run.sentinel()
check(left == [], f"every fixture process is gone: {left}")
```

A run sets up four boundaries, each working by process identity (pid AND start time, signalled through a pidfd),
never by command name:
- **Signals:** while a run is owned, SIGTERM, SIGINT and SIGHUP end what runs under the test (TERM, then KILL), daemons such as a tmux server or PostgreSQL included, and raise SystemExit in the main thread, so every `finally` runs without a pool first waiting out its cases. From the signal on no other thread starts a process; a thread that only polls checks `fixture_processes.stopping`.
- **The parent's death:** each fixture process gets `PR_SET_PDEATHSIG` against the process that started it, so the
  kernel ends the chain even when the test is SIGKILLed.
- **The run's mark:** every process the run starts inherits a per-run `SWITCHYARD_TEST_FIXTURE_RUN` id. At the end,
  each marked or recorded identity is sent TERM, then KILL.
- **A guardian:** a process in a session of its own waits for the test to end, then stops whatever still carries
  the mark. It is what cleans up after a SIGKILLed test, including a command's own children, which no parent-death
  signal reaches.

`tests/fixture_processes_test.py` ends a harness every way a test can end, and checks each fixture process is gone
while a decoy with the same command line survives. The ways are: success, a failed check, TERM, INT, HUP, SIGKILL,
and SIGKILL with the guardian killed too.

**A suite whose own processes daemonise** (a real tmux server, PostgreSQL) runs its whole `main` as an owned run: `raise SystemExit(fixture_processes.owned_main(main))`. It also fails the suite when a process the run can identify is still alive after the cleanup. A shell suite re-executes itself under `tests/fixture_processes.py`: `if [[ -z "${SWITCHYARD_TEST_FIXTURE_RUN:-}" ]]; then exec python3 -B "$(dirname "${BASH_SOURCE[0]}")/fixture_processes.py" bash "${BASH_SOURCE[0]}" "$@"; fi`. An environment a test builds from nothing (`env={...}`, `env -i`) must carry `fixture_processes.mark()`, or what it starts is not found at the end. A child that may drop the mark (`env -i`) records itself before it execs with `preexec_fn=run.tracked_from_birth()`. Where ownership cannot reach, give the child a parent-death signal or a pid namespace. A harness that must leave a signal it already ignores (`nohup`) ignored passes `owned(..., keep_ignored=True)`.
