# SYRD-1034: Researcher default is Gemini Neon (Low); retire Gemini Hydrogen

The User on 2026-12-20: "hydrogen has been superceded by helium". Then on 2026-12-21: "thinking researcher should be
neon low", and "hydrogen is being superceded by helium so it should be retired".

This supersedes SYRD-889's Researcher default and retires the Gemini Hydrogen family outright in favor of Gemini Helium
at the same level (`low`, `medium`, `high`, `xhigh`).

## What changed

- **New Researcher default (`gemini-4-neon-low`).** `research_stage.RESEARCHER_DEFAULT_MODEL` is now
  `gemini-4-neon-low`. `switchyard new`'s Researcher picker (recorded and live `agy models` alike), `switchyard
  research-stage <project> enable` with no `--model`, and `team-launcher <project> design --researcher-runtime agy`
  without `--researcher-model` all select `gemini-4-neon-low`.
- **Recorded agy catalog (v6, 2026-12-21).** `runtime_catalog.RECORDED_MODELS["agy"]` removes Hydrogen, adds
  `gemini-4-neon-low` ("Gemini Neon (Low)", "a new Researcher's default") and `gemini-helium-high` ("Gemini Helium
  (High)", explicit choice replacing retired Gemini Hydrogen), and keeps `gemini-3.7-flash-high` first so no other agy
  role's default moves. `runtime_catalog.py` now uses a relative import of `prompt_schema` so served modules
  (`provider_fallback`) can import it cleanly in the release layout.
- **Explicit distinction: retired model vs retired default.**
  - `runtime_catalog.RETIRED_MODELS` lists models retired outright (the four Hydrogen levels on `agy` mapped to their
    matching `gemini-helium-{low,medium,high,xhigh}` counterparts — note there is no `4-` in Helium's id).
  - `runtime_catalog.RETIRED_DEFAULT_MODELS` includes both retired defaults (`claude-opus-5` → `claude-opus-5-5`,
    SYRD-886) and `RETIRED_MODELS`.
  - `RETIRED_DEFAULT_SINCE_CATALOG` applies only to retired defaults (`claude-opus-5`), never to models retired
    outright.
- **Upgrade migration (`role_model_selection.retired_default_moves` / `retired_fallback_moves`).** `switchyard
  upgrade` moves every active role, disabled role saved in `retired_workflow_roles`, and stored workflow fallback
  configured with a retired model to its replacement at the same level — even when the role chose it explicitly
  (`model_selected_at`), when the tenant was created at a current catalog version, or when `retired_defaults_moved`
  was already populated. Role moves are recorded on the role (`retired_default_moved`), fallback moves are recorded in
  `retired_fallbacks_moved` and deduplicated across `<project>.json`, `workflow.json`, `plan.json`, and
  `<project>.project.json`, both are reported as "a retired model" (distinct from "a retired default"), and both
  `project.role_models` and detached role blocks (`project.research`, `project.documentation`, `project.router`)
  follow. Models retired outright are not written to `retired_defaults_moved`. Existing Researchers on Neon Low or
  Helium are unaffected. For the live board database, `director_onboarding_state` marks a board workflow holding
  retired fallbacks as pending, and `workflow_manage migrate-director-onboarding` (run by `switchyard finish-upgrade`)
  migrates the board's stored workflow to Helium and updates the projection.
- **Refusal on every new-configuration path.** Every new-configuration path refuses a retired Hydrogen model and names
  its exact Helium replacement:
  - `switchyard new` (interactive picker hides Hydrogen even when live `agy models` still lists it and refuses direct,
    custom, and preset entry; `--from` design artifact, `team-launcher design`, `new_project_command`, and
    `new_project_workflow` refuse it);
  - `switchyard research-stage <project> enable --model` (and `researcher_launcher_settings`,
    `router_launcher_settings`);
  - `switchyard set-role-runtime --model` (and `role_runtime.preflight`, `reconcile-role-models --model`, and
    stopped-project model repair);
  - newly submitted workflow document `fallbacks` (`provider_fallback.refuse_retired_role_fallbacks`, called by
    `app.apply_workflow`, `workflow_manage validate`/`apply`, and `new_project_workflow.compose`). Reading or
    projecting an already-stored workflow document (`workflow_config.validate`, `notify_listener.refresh_workflow`,
    `workflow_launcher.project_roles`) never fails on a stored retired fallback, and unrelated workflow edits on a
    tenant not yet upgraded are not blocked.
- **Help, docs and skill.** Updated `switchyard_dispatch.py`, `workflow_manage.py`, `docs/team-launcher.md`,
  `docs/onboarding/switchyard-director-guide.md`, and `skills/switchyard-director/SKILL.md`. Left `docs/syrd-889-*.md`
  and `docs/syrd-890-*.md` intact as history.

## Verification

- `tests/researcher_default_model_test.py`: updated SYRD-889 defaults to Neon Low (recorded and live catalog) and
  added refusal tests across all four new-configuration paths.
- `tests/role_model_selection_test.py`: added `retired_hydrogen` case verifying upgrade migration of an explicitly
  chosen Hydrogen Researcher (and all four levels) at current catalog version, artifact update, move record, unaffected
  Neon Low / Helium / explicit Opus 5 roles, and no-op repeat upgrade.
- `tests/detached_role_model_survives_test.py` and `tests/research_stage_test.py`: updated Researcher fixture defaults.
- `tests/role_plan_prompt_boundary_test.py`: patched `GOLDEN` by the measured catalog v6 / Neon Low / Helium High delta.
- `tests/release_layout_imports_test.py`: removed `runtime_catalog` from `CLIENT_ONLY` now that it holds no
  `scripts.`-qualified imports and is imported by `provider_fallback`.
