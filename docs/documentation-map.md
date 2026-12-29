# Switchyard documentation

Use this page to find the current way to operate Switchyard. It is both the
human-facing capability index and the boundary between maintained instructions
and historical evidence.

## What is authoritative

When two surfaces disagree, use this order:

1. The installed command's `--help` for its names, flags and defaults.
2. A ticket's live `workflow_actions` and the board's `/api/workflow` document
   for stages, actors, gates and transitions in that project.
3. The role skills for authority, invariants and failure handling while an LLM
   role is working.
4. The maintained guides below for explanations and procedures.

The first two are generated from the release and project that are actually
running. Do not copy a transition or option from a historical ticket record.

## Find a task

| I need to | Start here | Confirm with |
|---|---|---|
| Install Switchyard on a new host | [Fresh-machine install](fresh-machine-install.md) | `./install --help`; `sudo ./install --dry-run` |
| Create and onboard a project | [Onboarding index](onboarding/README.md), then [project provisioning](ticket-board-project-provisioning.md) | `switchyard new --help` |
| See projects and attach to a role | [Launcher: attaching](team-launcher.md#attaching-to-a-role) | `switchyard status --help`; `switchyard attach --help` |
| Start or stop a whole project | [Launcher](team-launcher.md) | `switchyard start --help`; `switchyard stop --help` |
| Route, review or move a ticket | [Board guide](onboarding/switchyard-board-guide.md) | the ticket's `workflow_actions`; `ticket-board-write <action> --help` |
| Decide what to rerun when reviewing | [Board guide: test evidence](onboarding/switchyard-board-guide.md#test-evidence-reuse-what-is-exact-rerun-for-a-reason) | the ticket's recorded evidence and candidate commit |
| Operate as the Director | [Director guide](onboarding/switchyard-director-guide.md) | the `switchyard-director` skill and `/api/workflow` |
| Recover a role, pane or display | [Role runtime](role-runtime.md), [runtime presentation](runtime-presentation.md), and [launcher](team-launcher.md) | `switchyard status --json`; `switchyard attach`, `recover-display`, `set-role-runtime` or `start --help` |
| Restart or start a role that is on a provider fallback | [Session recovery on a fallback](session-recovery-on-fallback.md) | `switchyard restart-role --help`; `GET /api/provider-fallbacks` |
| Upgrade a tenant | [Launcher: upgrading](team-launcher.md#upgrading-a-tenant) | `switchyard upgrade --dry-run <project>`; `switchyard release-status <project>` |
| Operate or recover a board service | [Board service](ticket-board-service.md) and [board supervisor](board-supervisor.md) | `switchyard release-status`; the service and supervisor status commands in those guides |
| Configure routing or review gates | [Board guide](onboarding/switchyard-board-guide.md) | `switchyard router-role`, `detective-role`, `documentation-gate`, `publisher`, `research-stage`, `plan-gate`, and `design-stage --help` |
| Scope work from a designer-owned, User-approved plan (the plan gate) | [Director guide: scoping from a plan](onboarding/switchyard-director-guide.md#scoping-from-a-plan-the-optional-plan-gate), and the [plan guide](onboarding/switchyard-plan-guide.md) | `switchyard plan-gate --help`; `ticket-board-write set-deliverable --help`; `request-scope-change --help` |
| Run a research spike: a question, an evidence-reviewed finding, back to the Director | [Director guide: research spikes](onboarding/switchyard-director-guide.md#research-spikes-the-optional-research-stage), and the [Researcher guide](onboarding/switchyard-researcher-guide.md) | `switchyard research-stage --help`; `ticket-board-write research-brief --help` |
| File a report to an upstream board, or several | [Board guide: report ancestry](onboarding/switchyard-board-guide.md#more-than-one-upstream-board-report-ancestry) | `ticket-board-read report-ancestors`; `ticket-board-write file-report --help` |
| Publish approved work | [Board guide: Publisher](onboarding/switchyard-board-guide.md#who-may-do-what) and [board service: publishing](ticket-board-service.md#publishing-a-push-by-the-implementer) | `switchyard publisher --help`; the ticket and publication comment |
| Prepare User acceptance | [Director guide: routing and holding](onboarding/switchyard-director-guide.md#routing-and-holding) | `ticket-board-write uat-instructions --help` and the ticket's User Review action |
| Mark a project complete (the User, from the board page), reopen it, and the "no work set up" notices | [Director guide: a project marked complete](onboarding/switchyard-director-guide.md#a-project-marked-complete); roles: [board guide: a project marked complete](onboarding/switchyard-board-guide.md#a-project-marked-complete); phone: [user notifications](user-notifications.md) | `curl -s "$TICKET_BOARD_URL/api/project-completion"`; `ticket-board-write reopen-project --help` |
| Pause all work in a project (drain, or stop now) and resume it | [Director guide: pausing all work](onboarding/switchyard-director-guide.md#pausing-all-work-drain-or-stop-now); roles: [board guide: when work is paused](onboarding/switchyard-board-guide.md#when-work-is-paused) | `ticket-board-read pause`; `ticket-board-write pause-work --help`; `ticket-board-write resume-work --help` |
| Handle provider quota or a quiet role | [Director guide: quota-safe monitoring](onboarding/switchyard-director-guide.md#after-routing-yield-quota-safe-monitoring) | `ticket-board-read holds`, `cohorts`, `leases` and `stall` |
| Spend Anthropic monthly API credits first with `claude-sdk` and fall back to plan quota | [Anthropic monthly API credits](anthropic-api-credits.md) | `/usr/local/lib/switchyard/<project>/claude-sdk --version`; `curl -s "$TICKET_BOARD_URL/api/provider-fallbacks"` |
| Say whether a project could make money (no Chinese provider, no training) | [The commercial setting](syrd-1092-commercial-setting.md) | `switchyard status`; `pkexec switchyard set-commercial --help` |
| Confirm that an account is not trained on, for a commercial project (the User) | [The training check](syrd-1097-training-check.md) | `switchyard status`; `pkexec switchyard set-commercial <project> --confirm-accounts` |
| Run a role on GLM with `claude-glm` | [GLM through Claude Code](glm-coding-plan.md) | `/usr/local/lib/switchyard/<project>/claude-glm --check-auth`; `ticket-board-read holds` |
| Run a role on a free OpenRouter model, and see the requests left today | [Free OpenRouter models through Hermes](openrouter-free-models.md) | `switchyard status`; `ticket-board-read holds` |
| Share the monthly API credits and the free daily requests between projects | [Shared allowances](shared-allowances.md) | `switchyard-shared-allowances status`; `switchyard status` |
| Turn testing in batches on, change it or turn it off | [Turn it on](onboarding/switchyard-director-guide.md#turn-batch-testing-on) | `ticket-board-write batch-testing --help` |
| Have a role judge what a test batch left over (the Detective) | [The Detective](onboarding/switchyard-director-guide.md#the-detective) | `switchyard detective-role --help`; `ticket-board-write batch-ticket --help` |
| Test main in batches, by a program or by hand | [Testing in batches](onboarding/switchyard-director-guide.md#testing-in-batches), then [SYRD-1221 test batches](syrd-1221-test-batches.md) | `ticket-board-read batches`; `ticket-board-write batch-run --help`, and `batch-start`, `batch-failure`, `batch-judge`, `batch-result` (each with `--help`) |
| See what fills `/tmp`, and what Switchyard removes there | [What sessions and sweeps leave in /tmp](temporary-space.md) | `switchyard status` |
| Diagnose an incident | [Fresh-machine incident settings](fresh-machine-install.md#host-settings-for-diagnosing-an-incident), then the affected service guide | `switchyard status --json`; `switchyard release-status`; service journals |
| Upgrade, deploy or roll back your own tenant without a password prompt | [Privileged actions](privileged-actions.md), and [rolling one tenant back](privileged-actions.md#rolling-one-tenant-back) | `switchyard privileged-action --help`; `switchyard upgrade <project> --dry-run` |
| Configure desktop, clipboard or screenshots | [Desktop access](desktop-access.md) | `switchyard approve-desktop --help`; `switchyard paste-image --help` |
| Give a role a copied image (Ctrl-V in its presentation tab, or a command) | [Desktop access: handing over one image](desktop-access.md#handing-over-one-image) | `switchyard paste-image --help` |
| Configure User phone notifications | [User notifications](user-notifications.md) | the setup and UAT commands in that guide |
| Change a role's agent or model | [Role runtime](role-runtime.md), and [the model list](syrd-1096-model-list.md) it asks with | `switchyard set-role-runtime --help`; `switchyard reconcile-role-models --help` |
| Configure or change ranked provider fallbacks (`provider_ranking`, `"ranked"`, `exclude`, `fallback_level`) | [Role runtime: ranked provider fallbacks](role-runtime.md#ranked-provider-fallbacks) and [Director guide](onboarding/switchyard-director-guide.md) | `curl -sS "$TICKET_BOARD_URL/api/workflow"`; `curl -sS "$TICKET_BOARD_URL/api/provider-fallbacks"` |
| Say how many model calls a ticket needs, or limit a role or fallback to small tickets (`size`, `max_size`) | [Director guide](onboarding/switchyard-director-guide.md), under "Per-ticket size", and [Role runtime: ranked provider fallbacks](role-runtime.md#ranked-provider-fallbacks) | `ticket-board-write set-size --help`; `ticket-board-read ticket <id>` |
| Say which ticket caused a break, so the repair's cost counts with it (Director only) | [Director guide: what a repair costs](onboarding/switchyard-director-guide.md#what-a-repair-costs) | `ticket-board-write set-caused-by --help`; `ticket-board-read ticket <id>` |
| Install, qualify or stop the host's local model service, or see what holds the GPU | [Local model service](local-model-service.md) | `switchyard local-model --help`; `switchyard local-model status` |
| Run or add tests | [Testing](testing.md) and [contributing](../CONTRIBUTING.md) | the repository's current test entry points |
| See how another tenant's board is doing: roles, listener, stalled deliveries | [Director guide: `/api/diagnostics`](onboarding/switchyard-director-guide.md#seeing-how-another-tenant-is-doing-apidiagnostics), then [SYRD-904 diagnostics](syrd-904-board-diagnostics.md) | `curl http://127.0.0.1:<port>/api/diagnostics` |
| See why a role's notice has not reached its pane | [Fresh pane notices](syrd-1089-fresh-pane-notices.md) | `switchyard status`; `held_by_pane` in `/api/diagnostics` |
| See how each model's tickets did (Director only): first-time passes, rounds, time and tokens per complexity level | [Director guide: results per model](onboarding/switchyard-director-guide.md#results-per-model) | `ticket-board-read model-results` |
| Let the board find the cheapest model and effort for each complexity level by trying, switch it on or off, or pin a level (Director only) | [Director guide: finding the cheapest setting](onboarding/switchyard-director-guide.md#finding-the-cheapest-setting-by-trying) | `ticket-board-write model-tries`, `ticket-board-read model-tries` |
| Have an attempt that is not worth repairing done again from main, on a stronger model (Audit, the Director) | [Director guide: an attempt that was not up to it](onboarding/switchyard-director-guide.md#an-attempt-that-was-not-up-to-it), [Board guide](onboarding/switchyard-board-guide.md) | `ticket-board-write restart-attempt` |
| Run a project on ephemeral benches (N interchangeable implementers and auditors), resize them, or switch back | [Director guide: ephemeral benches](onboarding/switchyard-director-guide.md#ephemeral-benches-n-interchangeable-implementers-and-auditors) | `switchyard ephemeral --help`; `switchyard new --ephemeral --concurrency N` |
| Review a candidate release in a disposable VM | [Board guide: test evidence](onboarding/switchyard-board-guide.md#test-evidence-reuse-what-is-exact-rerun-for-a-reason), then [the review VM](syrd-857-test-vm.md) | `tests/vm_kit/vm_kit.py --help` |
| Run a project in its own VM (opt-in): the host setup, making, starting and stopping it, and its status | [Project VM runner](project-vm-runner.md) | `scripts/switchyard-project-vm --help`; `switchyard-project-vm status` |

For a low-context route through authority, evidence and failure handling, use
the [LLM operations reference](llm-operations.md).

## Discover what changed before an upgrade

Switchyard installs the checkout you selected; pulling a checkout does not
change the installed release. Before upgrading a tenant:

1. Read the commits and maintained-document diffs between the installed source
   and the candidate source. Ticket records explain individual changes, but
   are evidence, not current instructions.
2. Run `switchyard upgrade <project> --dry-run` from the candidate release.
   It reports the generated artifacts and migrations it would change.
3. Run `switchyard release-status <project>` to compare the shared release,
   deployed board, live build and upgrade journals.
4. Check the current help for any command you will use. New capabilities are
   discoverable from `switchyard --help`; exact flags live under the
   subcommand's own `--help`.
5. Follow [Upgrading a tenant](team-launcher.md#upgrading-a-tenant). The root
   phase and Director-owned phase are separate; do not improvise around a
   refusal or incomplete journal.

There is no hand-maintained release-note list that duplicates every command.
The command help, this task index, and the diff of maintained documents are the
upgrade discovery surfaces.

## Maintained, normative surfaces

These files describe current behavior and must change when that behavior
changes.

| Surface | Scope |
|---|---|
| [`README.md`](../README.md) | Installation, version selection and the generated top-level command list |
| [`docs/onboarding/`](onboarding/README.md) | Project-agnostic onboarding copied into new projects; board, Director, Librarian, Researcher, plan and methodology guides |
| [`skills/switchyard-board/SKILL.md`](../skills/switchyard-board/SKILL.md) | Shared role authority, board operations, evidence and wait handling |
| [`skills/switchyard-director/SKILL.md`](../skills/switchyard-director/SKILL.md) | Director-only controls and recovery procedures |
| [`skills/switchyard-librarian/SKILL.md`](../skills/switchyard-librarian/SKILL.md) | Librarian-only documentation decision contract |
| [`skills/switchyard-router/SKILL.md`](../skills/switchyard-router/SKILL.md) | Router-only routing contract; reads the project's Router prompt from the board at each ticket |
| [`skills/switchyard-detective/SKILL.md`](../skills/switchyard-detective/SKILL.md) | Detective-only contract: judge one test batch, file a ticket for each cause, record the result |
| [LLM operations reference](llm-operations.md) | Small retrieval index into the skills, live workflow and command help |
| [Launcher guide](team-launcher.md) | Project lifecycle, roles, panes, provisioning and upgrades |
| [Board service](ticket-board-service.md), [supervisor](board-supervisor.md), and [provisioning](ticket-board-project-provisioning.md) | Board installation, operation, migration and tenant artifacts |
| [Fresh-machine install](fresh-machine-install.md) and [host dependencies](switchyard-new-host-dependencies.md) | Host preparation and installation |
| [Role runtime](role-runtime.md), [runtime presentation](runtime-presentation.md), and [desktop access](desktop-access.md) | Agent runtime, display slots and desktop policy |
| [Anthropic monthly API credits](anthropic-api-credits.md) | `claude-sdk` runtime install, `~/.config/switchyard/anthropic-api-credits.key` setup, credit-first fallback, refill probe, and parity gaps |
| [The commercial setting](syrd-1092-commercial-setting.md) | `commercial: yes` or `no`, the host/provider rule (SYRD-1180), what is checked where |
| [The training check](syrd-1097-training-check.md) | What each provider says about training, when a commercial project is refused an account, how the User confirms one, OpenRouter's exclusion |
| [The model list](syrd-1096-model-list.md) | The numbered model question of `switchyard new`, `set-role-runtime` and `add-role`, which decides a role's runtime: what Enter takes, where each list comes from, what is left out |
| [GLM through Claude Code](glm-coding-plan.md) | `claude-glm`: the endpoint and model a role declares, what to buy, where the key goes, turning a role on and off, usage, limits, and how it is kept apart from the Claude login |
| [Free OpenRouter models through Hermes](openrouter-free-models.md) | A Hermes role on a `:free` model: turning it on, the daily limit and its hold, busy providers, no credit, and how paid models are kept out |
| [Shared allowances](shared-allowances.md) | The host service that reserves a ticket's share of the API credits or the free OpenRouter requests before it starts: setting it up, what is counted, refusals, a damaged record |
| [Privileged actions](privileged-actions.md) | Which privileged actions a tenant runs without a prompt, for whom, and why that stays safe |
| [User notifications](user-notifications.md) | User phone notification setup and operation |
| [Local model service](local-model-service.md) | The opt-in host-wide local model service: approval, installation, GPU memory, idle stop, qualification and removal |
| [SYRD-727 Hermes ticket boundary](syrd-727-hermes-ticket-boundary.md) | What "fresh" means for a Hermes role: no memory or session search, the board's check and `/new now`, continuation, recovery, rollback |
| [Project VM runner](project-vm-runner.md) | The opt-in project VM: the User's one-time host setup, the VM account, the runner's commands, the limits qemu runs with, the board forward and the status any account reads |
| [SYRD-857 review VM](syrd-857-test-vm.md) | Installing a candidate in a disposable VM for review: the kit's commands, how every VM is bounded, the stand-in CLIs and why they cannot reach a real tenant |
| [SYRD-693 local-Qwen canary](syrd-693-local-qwen-canary.md) | The live canary's evidence and what it decides: which roles may run local Qwen, one role per host, attended windows |
| [Git update hook](git-update-hook.md), [testing](testing.md), and [`CONTRIBUTING.md`](../CONTRIBUTING.md) | Repository policy and contribution checks |
| [`examples/workflows/inspection.json`](../examples/workflows/inspection.json) | Executable example workflow; validate it as configuration, not prose |

The onboarding copies in a tenant carry a source-commit header. They are
snapshots, not a second source: edit `docs/onboarding/` here and let the upgrade
path refresh unchanged copies. `DIRECTOR_ONBOARDING.md` and
`DESIGNER_ONBOARDING.md` are generated by `scripts/project_onboarding.py`; fix
their generator rather than an installed copy.

## Historical and evidence records

Everything in this section is non-normative. It may accurately explain why a
decision was made while naming commands, paths or behavior that no longer
exist.

| Records | Meaning |
|---|---|
| `docs/syrd-*.md` and `docs/pgu-*.md` | Ticket-specific designs, results and rollout evidence |
| [`docs/switchyard-director-handoff.md`](switchyard-director-handoff.md) and the dated `docs/director-handoff*.md` files | Point-in-time project handoffs, tenant maps and host state |
| [`docs/ticket-board-boardsvc-peer-auth-runbook.md`](ticket-board-boardsvc-peer-auth-runbook.md), [`docs/tailscale-resolved-nm-runbook.md`](tailscale-resolved-nm-runbook.md), and [`docs/ticket-board-collation-maintenance.md`](ticket-board-collation-maintenance.md) | One-host or one-cutover runbooks retained as evidence |
| [`docs/switchyard-project-setup-design.md`](switchyard-project-setup-design.md) and [`docs/board_workflow_engine_design.md`](board_workflow_engine_design.md) | Unimplemented or superseded design drafts |
| [`docs/refactor/`](refactor/) | SYRD-272 refactor inventory and final report |
| [`docs/size-review/`](size-review/) | Machine-consumed carried-exception data, not guidance |
| `docs/validator_audit.md`, `docs/otto-milestone-1-hand-standup.md`, `docs/board-ui-functional-audit-PGU-504.md`, and the two prompt samples | Dated audits, exercises and packet samples |

If a maintained guide links to one of these, use it for rationale or evidence
only. Return here or to command help before acting.

## Maintenance rule

Add a new current procedure to an existing maintained guide whenever possible.
If a ticket needs a durable evidence record, name it with its ticket ID and
link back to the maintained guide it informed. Do not promote a ticket record
into a second command manual. When behavior retires, remove it from every
maintained surface and leave any historical account clearly in this category.
