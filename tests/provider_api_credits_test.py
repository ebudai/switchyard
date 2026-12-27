#!/usr/bin/env python3
"""SYRD-1032: Anthropic monthly API credits allowance, exhaustion hold, refill restore, credential isolation, visibility.

Covers every acceptance requirement offline (no paid API calls):
* Allowance split (both ways): `provider_allowance` Python/SQL parity and bidirectional
  hold isolation in `provider_target_hold_until` (API credits vs `claude` plan vs `agy` Claude).
* Validation parity: `validate_role_fallbacks` (Python and SQL) agree on `billing` declarations,
  refusing `claude` + `api_credits`, non-ephemeral `api_credits`, and embedded API keys.
* Exhausted-credit refusal -> hold -> fallback switch -> bounded refill probe (exhausted defer,
  then 200 OK resolve) -> primary restore at fresh-session boundary (against stubbed API).
* Credential handling & `claude` pane leak guards: tenant-uid-only `0600` non-symlink key file,
  process-only injection without argv exposure, multi-layer `claude` leak prevention (including
  real subprocess env proof), and zero secret exposure in logs, board APIs, `switchyard status`,
  and recovery packets.
* Visibility: `GET /api/provider-fallbacks` and `switchyard status` show per-role `credits_allowance`
  (primary/fallback, held/available, and reason).
"""

from __future__ import annotations

import copy
import io
import json
import os
import subprocess
import sys
import tempfile
import threading
import time
import urllib.error
import urllib.request
from datetime import datetime, timedelta, timezone
from pathlib import Path
from types import SimpleNamespace
from typing import Any

ROOT = Path(__file__).resolve().parents[1]
for extra in (str(ROOT), str(ROOT / "tests")):
    if extra not in sys.path:
        sys.path.insert(0, extra)

from tmux_bus_isolation import isolate_tmux_bus  # noqa: E402

isolate_tmux_bus()
os.environ.pop("TICKET_BOARD_PROJECT", None)

import psycopg  # noqa: E402
import ticket_board_write_api_test as fixture  # noqa: E402
from assigned_implementation_queue_test import build_board, workflow  # noqa: E402
from scripts import (  # noqa: E402
    launch_environment,
    project_config_json,
    project_identity,
    provider_fallback_status,
    provider_fallback_switch,
    role_command,
    workflow_launcher,
)
from scripts.ticket_board import (  # noqa: E402
    api_credits,
    notification_eligibility,
    notify_listener as nl,
    pane_activity_gate as gate_mod,
    provider_fallback,
    provider_quota,
    quota_hold,
    workflow_config,
)
from temporary_cluster import temporary_cluster  # noqa: E402

CHECKS = 0
FAKE_SECRET = "sk-ant-api03-TESTSECRETKEY0123456789abcdef"
EXHAUSTED_TEXT = (
    "Your credit balance is too low to access the Anthropic API. "
    "Please go to Plans & Billing to upgrade or purchase credits."
)


def check(cond: object, msg: object) -> None:
    global CHECKS
    assert cond, msg
    CHECKS += 1


def _dec(val: Any) -> Any:
    if isinstance(val, (bytes, bytearray, memoryview)):
        return val.decode("utf-8", errors="replace")
    return val


def _dec_json(val: Any) -> Any:
    val = _dec(val)
    return json.loads(val) if isinstance(val, str) else val


def _get_json(url: str) -> Any:
    with urllib.request.urlopen(url, timeout=5) as resp:
        return json.loads(resp.read().decode("utf-8"))


def _workflow_credit_first() -> dict[str, Any]:
    doc = workflow(ROOT)
    for role in doc["roles"]:
        if role["name"] == "main":
            role["runtime"] = "hermes"
            role["ephemeral"] = True
            role["billing"] = "api_credits"
            role["fallbacks"] = [
                {"runtime": "claude", "model": "claude-opus-5-5", "effort": "high"},
                {"runtime": "agy", "model": "claude-sonnet-4-5"},
            ]
        elif role["name"] == "ops":
            role["runtime"] = "claude"
            role["active"] = True
        elif role["name"] == "app":
            role["runtime"] = "agy"
            role["active"] = True
        elif role["name"] == "audit":
            role["runtime"] = "codex"
    return doc


def test_allowance_split_and_validation_parity(conn: psycopg.Connection[Any]) -> None:
    # 1. provider_allowance Python & SQL parity (2-arg and 3-arg).
    two_arg_cases = [
        ("claude-sdk", "claude-opus-5-5", "anthropic_api_credits"),
        ("claude-sdk", "", "anthropic_api_credits"),
        ("claude", "claude-opus-5-5", ""),
        ("agy", "claude-sonnet-4-5", "claude"),
        ("agy", "gemini-4-neon-high", "gemini"),
        ("hermes", "claude-opus-5-5", ""),
        ("codex", "gpt-5.6-sol", ""),
    ]
    for rt, model, expected in two_arg_cases:
        py_val = provider_fallback.provider_allowance(rt, model)
        sql_val = _dec(conn.execute("SELECT ticket_board.provider_allowance(%s, %s)", (rt, model)).fetchone()[0])
        check(py_val == expected, f"py 2-arg provider_allowance({rt!r}, {model!r}) == {py_val!r}")
        check(sql_val == expected, f"sql 2-arg provider_allowance({rt!r}, {model!r}) == {sql_val!r}")

    three_arg_cases = [
        ("hermes", "claude-opus-5-5", "api_credits", "anthropic_api_credits"),
        ("hermes", "claude-opus-5-5", "plan", ""),
        ("claude", "claude-opus-5-5", "api_credits", ""),  # claude CLI NEVER uses API credits
        ("agy", "claude-sonnet-4-5", "plan", "claude"),
        ("agy", "claude-sonnet-4-5", "api_credits", "anthropic_api_credits"),
        ("claude-sdk", "claude-opus-5-5", "plan", "anthropic_api_credits"),
    ]
    for rt, model, billing, expected in three_arg_cases:
        py_val = provider_fallback.provider_allowance(rt, model, billing)
        sql_val = _dec(conn.execute(
            "SELECT ticket_board.provider_allowance(%s, %s, %s)", (rt, model, billing)
        ).fetchone()[0])
        check(py_val == expected, f"py 3-arg provider_allowance({rt!r}, {model!r}, {billing!r}) == {py_val!r}")
        check(sql_val == expected, f"sql 3-arg provider_allowance({rt!r}, {model!r}, {billing!r}) == {sql_val!r}")

    check(
        provider_fallback.model_family("claude-sdk", "") == "claude"
        and _dec(conn.execute("SELECT ticket_board.model_family('claude-sdk', '')").fetchone()[0]) == "claude",
        "claude-sdk maps to claude model family in Python and SQL",
    )

    # 2. Validation parity: valid documents pass both Python and SQL.
    valid_doc = _workflow_credit_first()
    workflow_config.validate(copy.deepcopy(valid_doc))
    conn.execute("SELECT ticket_board.validate_declared_workflow(%s::jsonb)", (json.dumps(valid_doc),))
    check(True, "credit-first workflow accepted by Python and SQL")

    # Fallback with explicit billing=plan and fallback with billing=api_credits on non-claude runtime.
    valid_fb_billing = copy.deepcopy(valid_doc)
    main_r = next(r for r in valid_fb_billing["roles"] if r["name"] == "main")
    main_r["billing"] = "plan"
    main_r["fallbacks"] = [
        {"runtime": "hermes", "model": "claude-opus-5-5", "billing": "api_credits"},
        {"runtime": "hermes", "model": "claude-opus-5-5", "billing": "plan"},
        {"runtime": "claude", "model": "claude-opus-5-5", "billing": "plan"},
    ]
    workflow_config.validate(copy.deepcopy(valid_fb_billing))
    conn.execute("SELECT ticket_board.validate_declared_workflow(%s::jsonb)", (json.dumps(valid_fb_billing),))
    check(True, "fallback billing declarations accepted by Python and SQL")

    # 3. Invalid documents rejected identically in Python AND Postgres.
    def bad_doc(mutate: Any) -> dict[str, Any]:
        d = copy.deepcopy(valid_doc)
        mutate(d)
        return d

    invalid_cases = [
        ("claude role with api_credits", bad_doc(lambda d: next(r for r in d["roles"] if r["name"] == "main").update(
            {"runtime": "claude", "billing": "api_credits"}
        ))),
        ("claude fallback with api_credits", bad_doc(lambda d: next(r for r in d["roles"] if r["name"] == "main").update(
            {"fallbacks": [{"runtime": "claude", "model": "claude-opus-5-5", "billing": "api_credits"}]}
        ))),
        ("non-ephemeral role with api_credits", bad_doc(lambda d: next(r for r in d["roles"] if r["name"] == "director").update(
            {"runtime": "hermes", "billing": "api_credits"}
        ))),
        ("role without runtime with api_credits", bad_doc(lambda d: next(r for r in d["roles"] if r["name"] == "user").update(
            {"ephemeral": True, "billing": "api_credits"}
        ))),
        ("unknown role billing", bad_doc(lambda d: next(r for r in d["roles"] if r["name"] == "main").update(
            {"billing": "enterprise"}
        ))),
        ("non-string role billing", bad_doc(lambda d: next(r for r in d["roles"] if r["name"] == "main").update(
            {"billing": 42}
        ))),
        ("unknown fallback billing", bad_doc(lambda d: next(r for r in d["roles"] if r["name"] == "main").update(
            {"fallbacks": [{"runtime": "hermes", "model": "claude-opus-5-5", "billing": "prepaid"}]}
        ))),
        ("role api_key forbidden", bad_doc(lambda d: next(r for r in d["roles"] if r["name"] == "main").update(
            {"api_key": FAKE_SECRET}
        ))),
        ("fallback api_key forbidden", bad_doc(lambda d: next(r for r in d["roles"] if r["name"] == "main").update(
            {"fallbacks": [{"runtime": "hermes", "model": "claude-opus-5-5", "anthropic_api_key": FAKE_SECRET}]}
        ))),
        ("duplicate fallback same billing", bad_doc(lambda d: next(r for r in d["roles"] if r["name"] == "main").update(
            {"fallbacks": [
                {"runtime": "hermes", "model": "claude-opus-5-5", "billing": "plan"},
                {"runtime": "hermes", "model": "claude-opus-5-5"},
            ]}
        ))),
    ]
    for label, doc in invalid_cases:
        py_failed = False
        try:
            workflow_config.validate(copy.deepcopy(doc))
        except ValueError:
            py_failed = True
        sql_failed = False
        try:
            with conn.transaction():
                conn.execute("SELECT ticket_board.validate_declared_workflow(%s::jsonb)", (json.dumps(doc),))
        except psycopg.Error:
            sql_failed = True
        check(py_failed and sql_failed, f"validation parity failed for {label}: py={py_failed} sql={sql_failed}")


def test_classifier_and_stubbed_probe(tmp: Path) -> None:
    # Classifier matches Anthropic exhausted credits, rejects non-credit errors, redacts secrets.
    hit = provider_quota.classify_anthropic_api_credits(EXHAUSTED_TEXT)
    check(
        hit is not None and hit["kind"] == "quota" and hit["limit"] == "anthropic_api_credits" and hit["reset_at"] is None,
        f"classified exhausted credits: {hit}",
    )
    redacted = provider_quota.classify_anthropic_api_credits(f"{EXHAUSTED_TEXT} key={FAKE_SECRET}")
    check(redacted is not None and FAKE_SECRET not in redacted["message"], f"secret redacted in classifier: {redacted}")

    for non_credit in (
        "",
        "overloaded_error: Overloaded",
        "authentication_error: invalid x-api-key",
        "rate_limit_error: Number of request tokens has exceeded your per-minute rate limit",
        "■ Quota exceeded. Check your plan and billing details.",
        "⚠ Quota exhausted. Increase your limits by adding AI credits to your billing account.",
    ):
        check(provider_quota.classify_anthropic_api_credits(non_credit) is None, f"must not classify {non_credit!r}")

    # Create valid 0600 key file in 0700 dir.
    key_dir = tmp / "creds"
    key_dir.mkdir(parents=True, mode=0o700)
    os.chmod(key_dir, 0o700)
    key_file = key_dir / "anthropic-api-credits.key"
    key_file.write_text(f"{FAKE_SECRET}\n", encoding="utf-8")
    os.chmod(key_file, 0o600)

    seen_reqs: list[tuple[str, dict[str, str], dict[str, Any]]] = []

    def stub_exhausted(req: urllib.request.Request, timeout: float = 15.0) -> Any:
        seen_reqs.append((req.full_url, dict(req.header_items()), json.loads(req.data.decode("utf-8"))))
        body = json.dumps({"type": "error", "error": {"type": "invalid_request_error", "message": EXHAUSTED_TEXT}}).encode()
        raise urllib.error.HTTPError(req.full_url, 400, "Bad Request", {}, io.BytesIO(body))

    res_exh = api_credits.probe_api_credits(key_path=key_file, opener=stub_exhausted)
    check(res_exh["status"] == "exhausted" and FAKE_SECRET not in json.dumps(res_exh), f"stubbed exhausted: {res_exh}")
    check(
        len(seen_reqs) == 1
        and seen_reqs[0][2]["model"] == "claude-haiku-5-5"
        and seen_reqs[0][2]["max_tokens"] == 1
        and seen_reqs[0][1].get("X-api-key") == FAKE_SECRET,
        f"minimal Haiku 5.5 probe payload verified: {seen_reqs[0][2]}",
    )

    class _OkResp:
        status = 200
        def __enter__(self) -> "_OkResp":
            return self
        def __exit__(self, *_a: Any) -> None:
            return None

    res_ok = api_credits.probe_api_credits(key_path=key_file, opener=lambda _req, timeout=15.0: _OkResp())
    check(res_ok == {"status": "available"}, f"stubbed 200 OK -> available: {res_ok}")

    def stub_auth_err(req: urllib.request.Request, timeout: float = 15.0) -> Any:
        body = f"invalid x-api-key: {FAKE_SECRET}".encode()
        raise urllib.error.HTTPError(req.full_url, 401, "Unauthorized", {}, io.BytesIO(body))

    res_auth = api_credits.probe_api_credits(key_path=key_file, opener=stub_auth_err)
    check(res_auth["status"] == "auth_error" and FAKE_SECRET not in json.dumps(res_auth), f"auth error redacted: {res_auth}")


def test_credential_isolation_and_claude_leak_guards(tmp: Path) -> None:
    key_dir = tmp / "iso"
    key_dir.mkdir(parents=True, mode=0o700)
    os.chmod(key_dir, 0o700)
    key_file = key_dir / "anthropic-api-credits.key"
    key_file.write_text(f"{FAKE_SECRET}\n", encoding="utf-8")
    os.chmod(key_file, 0o600)

    # 1. Strict file/dir permission and symlink checks.
    check(api_credits.read_api_credits_key(key_file) == FAKE_SECRET, "reads valid 0600 tenant-uid key file")

    # Wrong permissions (0640, 0644) refused without leaking key.
    os.chmod(key_file, 0o640)
    try:
        api_credits.read_api_credits_key(key_file)
        check(False, "must refuse 0640 key file")
    except api_credits.CredentialError as exc:
        check("unsafe mode" in str(exc) and FAKE_SECRET not in str(exc), f"refused 0640 safely: {exc}")
    os.chmod(key_file, 0o600)

    # Wrong uid refused.
    try:
        api_credits.read_api_credits_key(key_file, expected_uid=os.geteuid() + 1)
        check(False, "must refuse wrong uid")
    except api_credits.CredentialError as exc:
        check("owned by uid" in str(exc) and FAKE_SECRET not in str(exc), f"refused wrong uid safely: {exc}")

    # Symlink refused (O_NOFOLLOW).
    link_file = key_dir / "symlink.key"
    link_file.symlink_to(key_file)
    try:
        api_credits.read_api_credits_key(link_file)
        check(False, "must refuse symlink")
    except api_credits.CredentialError as exc:
        check("symlink" in str(exc) and FAKE_SECRET not in str(exc), f"refused symlink safely: {exc}")

    # Group-writable parent dir refused.
    os.chmod(key_dir, 0o770)
    try:
        api_credits.read_api_credits_key(key_file)
        check(False, "must refuse group-writable dir")
    except api_credits.CredentialError as exc:
        check("unsafe mode" in str(exc) and FAKE_SECRET not in str(exc), f"refused 0770 dir safely: {exc}")
    os.chmod(key_dir, 0o700)

    # 2. launch_environment strips ANTHROPIC_API_KEY and ANTHROPIC_AUTH_TOKEN.
    clean = launch_environment.launch_environment({
        "PATH": "/usr/bin:/bin",
        "ANTHROPIC_API_KEY": FAKE_SECRET,
        "ANTHROPIC_AUTH_TOKEN": "tok-secret",
        "HOME": str(tmp),
    })
    check("ANTHROPIC_API_KEY" not in clean and "ANTHROPIC_AUTH_TOKEN" not in clean,
          f"launch_environment strips Anthropic API key env vars: {clean}")

    # 3. claude CLI pane guard in role_command.cli_command_for_role.
    def _role(cli: str, *, billing: str = "", extra_env: dict[str, str] | None = None) -> project_identity.RoleConfig:
        role_env = dict(extra_env or {})
        if billing:
            role_env[api_credits.ROLE_BILLING_ENV] = billing
        return project_identity.RoleConfig(
            role="main", slot=1, detached=False, tmux_session="pgu-main", target="pgu-main:0.0",
            workdir=str(tmp), cli=[cli], model="claude-opus-5-5", model_arg="--model",
            effort="high", yolo=True, extra_args=[], resume_mode="flag", resume_flag="--resume",
            resume_subcommand="", fresh_session_per_ticket=True, live_commands=[cli],
            env=role_env, ephemeral=True,
        )

    claude_cmd = role_command.cli_command_for_role(_role("claude"), session_dir=tmp / "sess")
    check("-u" in claude_cmd and "ANTHROPIC_API_KEY" in claude_cmd and FAKE_SECRET not in " ".join(claude_cmd),
          f"claude pane command explicitly unsets ANTHROPIC_API_KEY: {claude_cmd[:12]}")

    # Real subprocess proof: even with ANTHROPIC_API_KEY exported in parent env, the claude pane's env prefix strips it!
    env_prefix_end = claude_cmd.index("claude")
    probe_env_cmd = [*claude_cmd[:env_prefix_end], "/usr/bin/env"]
    proc = subprocess.run(
        probe_env_cmd,
        env={**os.environ, "ANTHROPIC_API_KEY": FAKE_SECRET, "ANTHROPIC_AUTH_TOKEN": "tok-leak"},
        capture_output=True, text=True, check=True,
    )
    child_env_lines = proc.stdout.splitlines()
    check(not any(line.startswith("ANTHROPIC_API_KEY=") for line in child_env_lines),
          "ANTHROPIC_API_KEY never reaches a claude CLI pane process")
    check(not any(line.startswith("ANTHROPIC_AUTH_TOKEN=") for line in child_env_lines),
          "ANTHROPIC_AUTH_TOKEN never reaches a claude CLI pane process")
    check(FAKE_SECRET not in proc.stdout, "secret value absent from claude child env")

    # Refuses explicit ANTHROPIC_API_KEY in role.env for a claude pane.
    try:
        role_command.cli_command_for_role(_role("claude", extra_env={"ANTHROPIC_API_KEY": FAKE_SECRET}), session_dir=tmp / "sess")
        check(False, "must refuse ANTHROPIC_API_KEY in role.env for claude")
    except ValueError as exc:
        check("refusing to pass ANTHROPIC_API_KEY" in str(exc), f"refused env leak on claude: {exc}")

    # Refuses billing=api_credits on a claude pane.
    try:
        role_command.cli_command_for_role(_role("claude", billing="api_credits"), session_dir=tmp / "sess")
        check(False, "must refuse billing=api_credits on claude")
    except ValueError as exc:
        check("cannot use api_credits" in str(exc), f"refused api_credits on claude: {exc}")

    # 4. API-billed non-claude role injects ANTHROPIC_API_KEY ONLY into its own process without argv exposure.
    api_role = _role("hermes", billing="api_credits")
    api_cmd = role_command.cli_command_for_role(api_role, session_dir=tmp / "sess")
    check(FAKE_SECRET not in " ".join(api_cmd) and "api_credits.py" in " ".join(api_cmd),
          f"API-billed role uses exec wrapper with no key in argv: {api_cmd}")

    # Real subprocess proof of exec wrapper: injects key into non-claude process, refuses claude.
    exec_cmd = api_credits.api_credits_exec_command(["/usr/bin/env"], key_path=key_file)
    check(FAKE_SECRET not in " ".join(exec_cmd), "exec wrapper argv contains no secret")
    exec_proc = subprocess.run(exec_cmd, env={"PATH": os.environ.get("PATH", "/usr/bin:/bin")},
                               capture_output=True, text=True, check=True)
    check(f"ANTHROPIC_API_KEY={FAKE_SECRET}" in exec_proc.stdout.splitlines(),
          "exec wrapper injects ANTHROPIC_API_KEY into API-billed process")

    try:
        api_credits.api_credits_exec_command(["claude", "--model", "claude-opus-5-5"], key_path=key_file)
        check(False, "exec wrapper must refuse claude")
    except ValueError as exc:
        check("claude" in str(exc), f"exec wrapper refused claude: {exc}")

    # Direct subprocess proof that `api_credits.py exec -- claude` itself refuses to exec claude.
    direct_claude = subprocess.run(
        [sys.executable, str(ROOT / "scripts/ticket_board/api_credits.py"), "exec", "--key-file", str(key_file), "--", "claude", "--version"],
        capture_output=True, text=True,
    )
    check(direct_claude.returncode == 2 and "refusing to pass ANTHROPIC_API_KEY to claude" in direct_claude.stderr,
          f"api_credits exec subcommand itself refuses claude: rc={direct_claude.returncode} err={direct_claude.stderr!r}")

    # 5. override_role_config switching from api_credits primary to claude fallback clears billing and strips key.
    switched = provider_fallback_switch.override_role_config(
        _role("hermes", billing="api_credits", extra_env={"ANTHROPIC_API_KEY": FAKE_SECRET}),
        runtime="claude", model="claude-opus-5-5", effort="high",
    )
    check(
        api_credits.ROLE_BILLING_ENV not in switched.env
        and "ANTHROPIC_API_KEY" not in switched.env
        and "ANTHROPIC_API_KEY" in switched.unset_env,
        f"switching to claude clears billing and strips ANTHROPIC_API_KEY: {switched}",
    )

    # 6. Workflow projection -> normal launch AND restore carry declared billing (Audit item 3).
    wf_doc = _workflow_credit_first()
    raw_cfg = {
        "project": wf_doc["project"],
        "repository": str(tmp),
        "roles": [],
    }
    projected = workflow_launcher.project_roles(raw_cfg, wf_doc)
    proj_main_raw = next(r for r in projected["roles"] if r["role"] == "main")
    check(
        proj_main_raw.get("env", {}).get(api_credits.ROLE_BILLING_ENV) == "api_credits",
        f"workflow_launcher.project_roles projects SWITCHYARD_ROLE_BILLING: {proj_main_raw}",
    )
    proj_main_role = project_config_json._role_from_json(wf_doc["project"], proj_main_raw, base=tmp, default_workdir=tmp)
    launch_cmd = role_command.cli_command_for_role(proj_main_role, session_dir=tmp / "sess")
    check(
        "api_credits.py" in " ".join(launch_cmd) and FAKE_SECRET not in " ".join(launch_cmd),
        f"normal launch from workflow declaration wraps API-billed role with key loader: {launch_cmd}",
    )
    # Restore via _fresh_primary_config preserves declared billing even if on-disk RoleConfig lacked it.
    unprojected_primary = _role("hermes", billing="")
    restored_primary = provider_fallback_switch._fresh_primary_config(
        unprojected_primary, declared={"runtime": "hermes", "billing": "api_credits"},
    )
    restore_cmd = role_command.cli_command_for_role(restored_primary, session_dir=tmp / "sess")
    check(
        restored_primary.env.get(api_credits.ROLE_BILLING_ENV) == "api_credits"
        and "api_credits.py" in " ".join(restore_cmd),
        f"restore carries declared api_credits billing into key loader: {restore_cmd}",
    )
    # Switching workflow billing back to plan removes SWITCHYARD_ROLE_BILLING on projection and restore.
    wf_plan = copy.deepcopy(wf_doc)
    next(r for r in wf_plan["roles"] if r["name"] == "main")["billing"] = "plan"
    projected_plan = workflow_launcher.project_roles(projected, wf_plan)
    proj_plan_raw = next(r for r in projected_plan["roles"] if r["role"] == "main")
    check(api_credits.ROLE_BILLING_ENV not in proj_plan_raw.get("env", {}),
          f"removing api_credits from workflow clears SWITCHYARD_ROLE_BILLING: {proj_plan_raw}")

    # 7. switch_role matches fallback by (runtime, model, billing) when same runtime/model has plan + api_credits (Audit item 4 & 5).
    captured_target: list[Any] = []
    from scripts import role_restart
    orig_lock = role_restart._lock
    orig_facts = role_restart.board_facts
    orig_preflight = role_restart.launch_preflight
    orig_await = role_restart._await_registration
    orig_reconnect = role_restart.reconnect_slots
    try:
        class _DummyLock:
            def close(self) -> None:
                return None

        role_restart._lock = lambda _cfg, _r: _DummyLock()
        role_restart.board_facts = lambda _cfg, _rn, opener=None: {
            "declared": {
                "name": "main", "runtime": "claude", "ephemeral": True, "active": True,
                "fallbacks": [
                    {"runtime": "hermes", "model": "claude-opus-5-5", "billing": "plan"},
                    {"runtime": "hermes", "model": "claude-opus-5-5", "billing": "api_credits"},
                ],
            },
            "leases": [],
            "registration": {"runtime": "claude"},
        }
        role_restart.launch_preflight = lambda *_a, **_k: []
        role_restart._await_registration = lambda *_a, **_k: {"process_pid": 9999}
        role_restart.reconnect_slots = lambda *_a, **_k: None

        def _capture_ensure(target_role: Any, **_k: Any) -> int:
            captured_target.append(target_role)
            return 0

        from scripts import team_launcher
        hermes_home = team_launcher.hermes_home_for_role(_role("hermes"), session_dir=tmp / "sess")
        hermes_home.mkdir(parents=True, exist_ok=True)
        (hermes_home / "config.yaml").write_text("model:\n  provider: ollama-cloud\n", encoding="utf-8")

        cfg_obj = SimpleNamespace(
            project="pgu", run_as_user="", board_url="http://127.0.0.1:1",
            role_state_isolation=False, session_dir=tmp / "sess",
            roles=[_role("claude")],
        )
        # SYRD-1180: isolate HOME so the host user's ~/.hermes cannot override the test's config.yaml/.env.
        prev_home = os.environ.get("HOME")
        os.environ["HOME"] = str(tmp)
        try:
            sw_res = provider_fallback_switch.switch_role(
                cfg_obj, config_path=tmp / "cfg.json", role_name="main", action="switch",
                runtime="hermes", model="claude-opus-5-5", billing="api_credits",
                runner=lambda *_a, **_k: SimpleNamespace(returncode=1, stdout="", stderr=""),
                ensure=_capture_ensure, pane_state_dir=tmp / "ps",
            )
        finally:
            if prev_home is None:
                os.environ.pop("HOME", None)
            else:
                os.environ["HOME"] = prev_home
        check(
            sw_res.get("status") == "switched"
            and len(captured_target) == 1
            and captured_target[0].env.get(api_credits.ROLE_BILLING_ENV) == "api_credits",
            f"switch_role matched api_credits fallback over plan entry with same runtime/model: {sw_res} {captured_target}",
        )
    finally:
        role_restart._lock = orig_lock
        role_restart.board_facts = orig_facts
        role_restart.launch_preflight = orig_preflight
        role_restart._await_registration = orig_await
        role_restart.reconnect_slots = orig_reconnect


def test_end_to_end_exhausted_switch_probe_restore(cluster: Any, admin: str, tmp: Path) -> None:
    tmp.mkdir(parents=True, exist_ok=True)
    doc = _workflow_credit_first()
    service_url = fixture.conninfo(cluster.socket_dir, cluster.port, "credits_board", fixture.SERVICE_ROLE)
    listener_url = fixture.conninfo(cluster.socket_dir, cluster.port, "credits_board", "ticket_board_listener")
    app = fixture.TicketBoardApp(
        cluster.root / "frames", cluster.root / "assets",
        project="pgu", ticket_prefix="PGU", database_url=service_url,
    )
    server = fixture.TicketBoardServer(("127.0.0.1", 0), app, director_notifier=fixture.QuietNotifier())
    fixture.TEST_WRITE_TOKEN = server.write_token
    threading.Thread(target=server.serve_forever, daemon=True).start()
    base_url = f"http://127.0.0.1:{server.server_port}"
    app.apply_workflow(doc, expected_revision=0, dry_run=False, caller_role="director")

    try:
        live_pids: set[tuple[int, int]] = set()
        orig_live = app.runtime_process_live
        app.runtime_process_live = staticmethod(lambda pid, start: (int(pid), int(start)) in live_pids)

        def reg(role: str, runtime: str, target: str, pid: int, start: int, expected_gen: int) -> dict[str, Any]:
            live_pids.add((pid, start))
            return app.register_runtime_assignment(
                role=role, runtime=runtime, target=target,
                worktree=str(tmp), session_dir=str(tmp / "sess"),
                process_pid=pid, process_start_time=start, process_uid=os.getuid(),
                expected_generation=expected_gen,
            )

        reg("director", "claude", "pgu-director:0.0", 7000, 100, 0)
        reg("main", "hermes", "pgu-main:0.0", 7001, 100, 0)
        reg("ops", "claude", "pgu-ops:0.0", 7002, 100, 0)
        reg("app", "agy", "pgu-app:0.0", 7003, 100, 0)

        # Bidirectional hold isolation in SQL before full e2e loop.
        with psycopg.connect(listener_url, autocommit=True) as lconn:
            lconn.execute(
                "SELECT ticket_board.note_listener_health(%s, clock_timestamp(), clock_timestamp(), 'test', %s::jsonb)",
                (os.getpid(), json.dumps({
                    "director": {"pane_up": True, "process_live": True, "model": "claude-opus-5-5"},
                    "main": {"pane_up": True, "process_live": True, "model": "claude-opus-5-5"},
                    "ops": {"pane_up": True, "process_live": True, "model": "claude-opus-5-5"},
                    "app": {"pane_up": True, "process_live": True, "model": "claude-sonnet-4-5"},
                })),
            )
            now_iso = datetime.now(timezone.utc).isoformat()
            reset_iso = (datetime.now(timezone.utc) + timedelta(hours=2)).isoformat()
            lconn.execute("SELECT ticket_board.note_provider_quota('ops', %s::jsonb)", (json.dumps({
                "runtime": "claude", "generation": 1, "pid": 7002, "start_time": 100,
                "session": "s-ops", "target": "pgu-ops:0.0", "source": "claude.StopFailure",
                "observed_at": now_iso, "turn": "t-ops-1", "message": "Claude plan quota hit",
                "limit": "five_hour", "reset_at": reset_iso, "grace_seconds": 60, "recheck_seconds": 1800,
            }),))
            lconn.execute("SELECT ticket_board.note_provider_quota('app', %s::jsonb)", (json.dumps({
                "runtime": "agy", "generation": 1, "pid": 7003, "start_time": 100,
                "session": "s-app", "target": "pgu-app:0.0", "source": "agy.screen",
                "observed_at": now_iso, "turn": "t-app-1", "message": "agy claude quota hit",
                "limit": "claude", "reset_at": reset_iso, "grace_seconds": 60, "recheck_seconds": 1800,
            }),))
            check(_dec_json(lconn.execute("SELECT ticket_board.provider_target_hold_until('claude', '', clock_timestamp())").fetchone()[0]).get("held") is True,
                  "claude plan is held")
            check(_dec_json(lconn.execute("SELECT ticket_board.provider_target_hold_until('agy', 'claude', clock_timestamp())").fetchone()[0]).get("held") is True,
                  "agy claude is held")
            check(_dec_json(lconn.execute("SELECT ticket_board.provider_target_hold_until('hermes', 'anthropic_api_credits', clock_timestamp())").fetchone()[0]).get("held") is False,
                  "claude plan + agy claude holds must NOT hold anthropic_api_credits")
            check(_dec_json(lconn.execute("SELECT ticket_board.provider_target_hold_until('claude-sdk', 'anthropic_api_credits', clock_timestamp())").fetchone()[0]).get("held") is False,
                  "claude plan + agy claude holds must NOT hold claude-sdk anthropic_api_credits")

        with psycopg.connect(admin, autocommit=True) as aconn:
            aconn.execute("UPDATE ticket_board.provider_quota_holds SET state = 'ended', ended_at = clock_timestamp(), end_reason = 'test_reset'")

        pane_state_dir = tmp / "pane-state"
        pane_state_dir.mkdir()
        store = nl.PaneHookStateStore(pane_state_dir)

        def set_pane_state(target: str, state_val: str, source: str, *, provider_error: dict[str, Any] | None = None) -> None:
            now = time.time()
            payload: dict[str, Any] = {
                "target": target, "state": state_val, "source": source, "updated_at": now,
                "turn_started_at": now - 10,
                "last_session_start": {"session_id": "sess-1", "observed_at": now - 60},
            }
            if provider_error is not None:
                payload["provider_error"] = provider_error
            safe = target.replace(":", "_")
            (pane_state_dir / f"{safe}.json").write_text(json.dumps(payload), encoding="utf-8")

        gate = gate_mod.PaneActivityGate(
            state_store=store,
            process_table_reader=lambda: [],
        )
        gate.role_targets = {"main": "pgu-main:0.0"}
        switched_calls: list[dict[str, Any]] = []
        probe_state = {"mode": "exhausted", "calls": 0}
        fake_now = [1000.0]
        log_records: list[str] = []

        class _Logger:
            def info(self, msg: str, *args: Any) -> None:
                log_records.append(msg % args if args else msg)
            def warning(self, msg: str, *args: Any) -> None:
                log_records.append(msg % args if args else msg)

        with psycopg.connect(listener_url, autocommit=True) as conn:
            # Create ticket T-1 and move to in_progress assigned to main via real HTTP API.
            created = fixture.post_json(
                base_url, "/api/tickets/actions/create_ticket",
                {"title": "Credit-first work", "body": "Test", "assignee": "director"}, caller="director", expect=201,
            )
            tid = created["ticket"]["id"]
            fixture.post_json(base_url, f"/api/tickets/{tid}/actions/route", {"assignee": "main"}, caller="director")

            next_pid = [7001]

            def fake_switcher(meta: dict[str, Any]) -> dict[str, Any]:
                switched_calls.append(meta)
                next_pid[0] += 1
                new_rt = meta["fallback_runtime"] if meta["action"] == "switch" else meta["primary_runtime"]
                row = conn.execute("SELECT generation FROM ticket_board.role_runtime_assignments WHERE role = 'main'").fetchone()
                gen = int(row[0]) if row else 0
                reg("main", new_rt, "pgu-main:0.0", next_pid[0], 200, gen)
                return {"status": "switched" if meta["action"] == "switch" else "restored"}

            def fake_prober() -> dict[str, Any]:
                probe_state["calls"] += 1
                mode = probe_state["mode"]
                if mode == "exhausted":
                    return {"status": "exhausted", "code": 400, "message": EXHAUSTED_TEXT}
                if mode == "auth_error":
                    return {"status": "auth_error", "code": 401, "message": "invalid x-api-key"}
                if mode == "error":
                    return {"status": "error", "message": "network unreachable"}
                return {"status": "available"}

            def make_listener() -> Any:
                return SimpleNamespace(
                    project="pgu",
                    activity_gate=gate.is_working,
                    workflow=doc,
                    logger=_Logger(),
                    fallback_switcher=fake_switcher,
                    api_credits_prober=fake_prober,
                    refresh_workflow=lambda _c: None,
                )

            listener = make_listener()
            # main is at work on its ticket, which therefore keeps its conversation (SYRD-1167).
            conn.execute("SELECT ticket_board.record_role_session_clear(%s, 'main')", (tid,))

            # Before exhaustion: /api/provider-fallbacks shows credits_allowance primary, held=False.
            st0 = _get_json(f"{base_url}/api/provider-fallbacks")
            main0 = next(r for r in st0["roles"] if r["role"] == "main")
            check(
                main0["mode"] == "primary"
                and main0["primary_allowance"] == "anthropic_api_credits"
                and main0["credits_allowance"] == {
                    "allowance": "anthropic_api_credits", "position": "primary",
                    "held": False, "reason": None, "until": None,
                },
                f"initial credits_allowance visible: {main0}",
            )
            status_lines0 = provider_fallback_status.format_project_lines("pgu", st0)
            check(any("credits (primary): available" in ln for ln in status_lines0),
                  f"switchyard status shows credits available: {status_lines0}")

            # Reject credit exhaustion recorded by a different process (wrong pid/start_time).
            set_pane_state(
                "pgu-main:0.0", "busy", "hermes.PreToolUse",
                provider_error={
                    "pane_pid": 99999, "pane_start_time": 100, "observed_at": time.time(),
                    "session_id": "sess-1", "message": EXHAUSTED_TEXT,
                },
            )
            qh_wrong = quota_hold.run(listener, conn)
            check("main" not in (qh_wrong.get("noted") or {}), f"must ignore credit error from another process: {qh_wrong}")

            # 1. Exhausted-credit refusal arrives from API-billed main -> quota_hold records anthropic_api_credits hold.
            set_pane_state(
                "pgu-main:0.0", "busy", "hermes.PreToolUse",
                provider_error={
                    "pane_pid": 7001, "pane_start_time": 100, "observed_at": time.time(),
                    "session_id": "sess-1", "message": f"{EXHAUSTED_TEXT} ({FAKE_SECRET})",
                },
            )
            qh = quota_hold.run(listener, conn)
            check(qh.get("noted", {}).get("main", {}).get("began") is True, f"quota_hold began on credit exhaustion: {qh}")

            # Direction B: anthropic_api_credits hold must NOT hold claude plan or agy claude!
            check(_dec_json(conn.execute("SELECT ticket_board.provider_target_hold_until('hermes', 'anthropic_api_credits', clock_timestamp())").fetchone()[0]).get("held") is True,
                  "anthropic_api_credits is held")
            check(_dec_json(conn.execute("SELECT ticket_board.provider_target_hold_until('claude', '', clock_timestamp())").fetchone()[0]).get("held") is False,
                  "anthropic_api_credits hold must NOT hold claude plan")
            check(_dec_json(conn.execute("SELECT ticket_board.provider_target_hold_until('agy', 'claude', clock_timestamp())").fetchone()[0]).get("held") is False,
                  "anthropic_api_credits hold must NOT hold agy claude")
            check(_dec_json(conn.execute("SELECT ticket_board.provider_target_hold_until('hermes', '', clock_timestamp())").fetchone()[0]).get("held") is False,
                  "anthropic_api_credits hold must NOT hold non-credits hermes")

            # Use the DEFAULT 14400s probe interval (no 60s override) to prove probe runs BEFORE deadline lapses!
            env_default = {"TICKET_BOARD_FALLBACK_SWITCH_BACKOFF_SECONDS": "0"}
            acts_busy = provider_fallback.run(listener, conn, environ=env_default, clock=lambda: fake_now[0])
            check(acts_busy == 0 and len(switched_calls) == 0, f"must not switch mid-turn: acts={acts_busy}")

            # 2. Pane reaches idle -> switches to fallback 1 (claude / claude-opus-5-5), reason=api_credits_exhausted.
            set_pane_state("pgu-main:0.0", "idle", "hermes.Stop")
            acts_sw = provider_fallback.run(listener, conn, environ=env_default, clock=lambda: fake_now[0])
            check(
                acts_sw == 1 and len(switched_calls) == 1
                and switched_calls[0]["fallback_runtime"] == "claude"
                and switched_calls[0]["reason"] == "api_credits_exhausted",
                f"switched to claude fallback on credit exhaustion: {switched_calls}",
            )

            # Visibility while held and on fallback: /api/provider-fallbacks and switchyard status.
            st1 = _get_json(f"{base_url}/api/provider-fallbacks")
            main1 = next(r for r in st1["roles"] if r["role"] == "main")
            check(
                main1["mode"] == "fallback"
                and main1["active_runtime"] == "claude"
                and main1["credits_allowance"]["position"] == "primary"
                and main1["credits_allowance"]["held"] is True
                and "credit balance is too low" in (main1["credits_allowance"]["reason"] or "").lower()
                and main1["primary_hold_cleared"] is False,
                f"visibility while held on fallback: {main1}",
            )
            status_lines1 = provider_fallback_status.format_project_lines("pgu", st1)
            check(any("credits (primary): held -" in ln and "credit balance is too low" in ln.lower() for ln in status_lines1),
                  f"switchyard status shows held credits with reason: {status_lines1}")

            # No secret leakage in logs, /api/provider-fallbacks, /api/provider-holds, status lines, or recovery packets.
            holds_api = _get_json(f"{base_url}/api/provider-holds")
            fixture.post_json(
                base_url, "/api/tickets/actions/hold_provider_account",
                {"runtime": "codex", "reason": "test recovery packet check"}, caller="director",
            )
            packet_api = _get_json(f"{base_url}/api/recovery-packet")
            fixture.post_json(
                base_url, "/api/tickets/actions/clear_provider_account_hold",
                {"runtime": "codex", "reason": "done checking recovery packet"}, caller="director",
            )
            for label, blob in (
                ("logs", "\n".join(log_records)),
                ("/api/provider-fallbacks", json.dumps(st1)),
                ("/api/provider-holds", json.dumps(holds_api)),
                ("switchyard status", "\n".join(status_lines1)),
                ("recovery packet", json.dumps(packet_api)),
            ):
                check(FAKE_SECRET not in blob, f"secret leaked into {label}")

            # 3. Default 14400s interval + moving stored deadline + listener restart durability (Audit item 2 & 5).
            def _remaining_seconds() -> float:
                r = conn.execute(
                    "SELECT extract(epoch FROM (deadline - clock_timestamp())) "
                    "FROM ticket_board.provider_quota_holds "
                    "WHERE lower(coalesce(evidence->>'limit', '')) = 'anthropic_api_credits' "
                    "ORDER BY id DESC LIMIT 1"
                ).fetchone()
                return float(r[0])

            def _shift_deadlines_back(seconds: float) -> None:
                with psycopg.connect(admin, autocommit=True) as aconn:
                    aconn.execute(
                        "UPDATE ticket_board.provider_quota_holds "
                        "SET deadline = deadline - make_interval(secs => %s) "
                        "WHERE lower(coalesce(evidence->>'limit', '')) = 'anthropic_api_credits'",
                        (seconds,),
                    )
                    aconn.execute(
                        "UPDATE ticket_board.role_provider_fallbacks "
                        "SET primary_hold_until = primary_hold_until - make_interval(secs => %s) "
                        "WHERE ended_at IS NULL AND primary_allowance = 'anthropic_api_credits'",
                        (seconds,),
                    )

            # Initial hold deadline includes the 300s lead margin (~14700s).
            rem0 = _remaining_seconds()
            check(14500.0 <= rem0 <= 14800.0, f"initial hold deadline includes 300s lead margin: {rem0:.1f}s")

            # Advance 14300s (remaining ~400s > 300s lead): probe MUST NOT fire yet.
            _shift_deadlines_back(14300.0)
            provider_fallback.run(listener, conn, environ=env_default, clock=lambda: fake_now[0])
            check(probe_state["calls"] == 0, f"probe must not fire before lead window: calls={probe_state['calls']}")

            # Simulate a full listener restart before the probe window arrives!
            listener = make_listener()

            # Advance another 150s (total 14450s; remaining ~250s <= 300s lead): restarted listener MUST probe!
            _shift_deadlines_back(150.0)
            acts_exh = provider_fallback.run(listener, conn, environ=env_default, clock=lambda: fake_now[0])
            rem_after_exh = _remaining_seconds()
            check(
                probe_state["calls"] == 1 and acts_exh == 0 and len(switched_calls) == 1
                and rem_after_exh > 14000.0,
                f"restarted listener probed exhausted and deferred deadline (~14700s): calls={probe_state['calls']} rem={rem_after_exh:.1f}s",
            )

            # Unanswered/inconclusive probes (401 auth_error and network error) MUST NOT clear the hold and MUST defer deadline.
            probe_state["mode"] = "auth_error"
            _shift_deadlines_back(14450.0)
            acts_auth = provider_fallback.run(listener, conn, environ=env_default, clock=lambda: fake_now[0])
            rem_after_auth = _remaining_seconds()
            check(
                probe_state["calls"] == 2 and acts_auth == 0 and rem_after_auth > 14000.0,
                f"auth_error kept hold and deferred full interval: calls={probe_state['calls']} acts={acts_auth} rem={rem_after_auth:.1f}s",
            )

            probe_state["mode"] = "error"
            _shift_deadlines_back(14450.0)
            acts_err = provider_fallback.run(listener, conn, environ=env_default, clock=lambda: fake_now[0])
            rem_after_err = _remaining_seconds()
            check(
                probe_state["calls"] == 3 and acts_err == 0 and 1900.0 <= rem_after_err <= 2200.0,
                f"network error kept hold and deferred bounded retry window (~2100s): calls={probe_state['calls']} acts={acts_err} rem={rem_after_err:.1f}s",
            )

            # 4. Credits refill! Shift into lead window with 200 OK -> hold clears without yanking in-flight ticket!
            probe_state["mode"] = "available"
            _shift_deadlines_back(rem_after_err - 200.0)
            acts_refill = provider_fallback.run(listener, conn, environ=env_default, clock=lambda: fake_now[0])
            check(probe_state["calls"] == 4 and acts_refill == 1 and len(switched_calls) == 1,
                  f"probe cleared hold without yanking in-flight ticket: calls={probe_state['calls']} switched={len(switched_calls)}")

            st2 = _get_json(f"{base_url}/api/provider-fallbacks")
            main2 = next(r for r in st2["roles"] if r["role"] == "main")
            check(
                main2["mode"] == "fallback"
                and main2["credits_allowance"]["held"] is False
                and main2["primary_hold_cleared"] is True,
                f"hold cleared while in-flight ticket finishes: {main2}",
            )

            # 5. Once T-1 leaves main (fresh-session boundary), primary is restored!
            fixture.post_json(base_url, f"/api/tickets/{tid}/actions/defer", {"reason": "boundary"}, caller="director")
            set_pane_state("pgu-main:0.0", "idle", "claude.Stop")
            acts_restore = provider_fallback.run(listener, conn, environ=env_default, clock=lambda: fake_now[0])
            check(
                acts_restore == 1 and len(switched_calls) == 2 and switched_calls[1]["action"] == "restore",
                f"restored primary on fresh-session boundary: {switched_calls}",
            )

            st3 = _get_json(f"{base_url}/api/provider-fallbacks")
            main3 = next(r for r in st3["roles"] if r["role"] == "main")
            check(
                main3["mode"] == "primary"
                and main3["active_runtime"] == "hermes"
                and main3["credits_allowance"]["position"] == "primary"
                and main3["credits_allowance"]["held"] is False,
                f"back on primary with credits available: {main3}",
            )
            status_lines3 = provider_fallback_status.format_project_lines("pgu", st3)
            check(any("credits (primary): available" in ln for ln in status_lines3),
                  f"switchyard status restored: {status_lines3}")

            # 6. Credits-as-fallback: exhaustion on an active api_credits fallback sets anthropic_api_credits hold (Audit item 4).
            doc_fb = copy.deepcopy(doc)
            for r in doc_fb["roles"]:
                if r["name"] == "ops":
                    r["ephemeral"] = True
                    r["billing"] = "plan"
                    r["fallbacks"] = [{"runtime": "hermes", "model": "claude-opus-5-5", "billing": "api_credits"}]
            app.apply_workflow(doc_fb, expected_revision=1, dry_run=False, caller_role="director")
            reg("ops", "hermes", "pgu-ops:0.0", 7010, 300, 1)
            conn.execute(
                "SELECT ticket_board.record_role_fallback_switch("
                "'ops', 1, 'claude', 'claude-opus-5-5', 'claude', 'claude-opus-5-5', "
                "'hermes', 'claude-opus-5-5', '', NULL, clock_timestamp() + interval '2 hours', 'provider_quota_hold')"
            )
            gate.role_targets["ops"] = "pgu-ops:0.0"
            set_pane_state(
                "pgu-ops:0.0", "idle", "hermes.Stop",
                provider_error={
                    "pane_pid": 7010, "pane_start_time": 300, "observed_at": time.time(),
                    "session_id": "sess-1", "message": EXHAUSTED_TEXT,
                },
            )
            listener_fb = make_listener()
            listener_fb.workflow = doc_fb
            qh_fb = quota_hold.run(listener_fb, conn)
            check(
                qh_fb.get("noted", {}).get("ops", {}).get("began") is True
                and _dec_json(conn.execute(
                    "SELECT ticket_board.provider_target_hold_until('hermes', 'anthropic_api_credits', clock_timestamp())"
                ).fetchone()[0]).get("held") is True,
                f"exhaustion on active api_credits fallback sets anthropic_api_credits hold: {qh_fb}",
            )
    finally:
        app.runtime_process_live = orig_live
        server.shutdown()
        server.server_close()


def test_refused_key_tells_director_once(admin: str, listener_url: str, tmp: Path) -> None:
    """SYRD-1205: a refused key is recorded as itself and the Director is told once per refused key.

    Runs on the board the end-to-end test leaves, which holds the credits. Each probe is the real one, on a real key
    file against a stubbed API, applied to the real database.
    """
    key_dir = tmp / "cfg"
    key_dir.mkdir(parents=True, mode=0o700)
    key_file = key_dir / "anthropic-api-credits.key"
    key_file.write_text(FAKE_SECRET + "\n", encoding="utf-8")
    key_file.chmod(0o600)

    def probe(answer: str) -> dict[str, Any]:
        def opener(req: Any, timeout: float = 0) -> Any:
            if answer == "error":
                raise urllib.error.URLError("network unreachable")
            code, message = (401, f"invalid x-api-key {FAKE_SECRET}") if answer == "auth_error" else (400, EXHAUSTED_TEXT)
            body = {"type": "error", "error": {
                "type": "authentication_error" if code == 401 else "invalid_request_error", "message": message}}
            raise urllib.error.HTTPError(req.full_url, code, "refused", {}, io.BytesIO(json.dumps(body).encode()))

        result = api_credits.probe_api_credits(key_path=key_file, opener=opener)
        check(result["status"] == answer, f"stubbed probe answers {answer}: {result}")
        return result

    log_lines: list[str] = []
    logger = SimpleNamespace(info=lambda msg, *a: log_lines.append(msg % a if a else msg),
                             warning=lambda msg, *a: log_lines.append(msg % a if a else msg))

    def apply(conn: Any, answer: str) -> None:
        api_credits.apply_probe_result(
            conn, probe(answer), db_now=datetime.now(timezone.utc), interval=14400.0, lead=300.0, logger=logger)

    with psycopg.connect(admin, autocommit=True) as aconn:
        def every_notice() -> list[str]:
            return [str(_dec_json(row[0])["payload"]["message"]) for row in aconn.execute(
                "SELECT detail FROM ticket_board.notification_trace WHERE event = 'enqueue' "
                "AND detail->>'dedupe_key' = 'api-credits-key-refused' ORDER BY id")]

        # The end-to-end test's one auth_error, through the listener's own round, has already told the Director.
        told_before = len(every_notice())
        check(told_before == 1, f"the listener's round told the Director of the refused key: {every_notice()}")

        def notices() -> list[str]:
            return every_notice()[told_before:]

        def history() -> list[dict[str, Any]]:
            return _dec_json(aconn.execute(
                "SELECT history FROM ticket_board.provider_quota_holds "
                "WHERE lower(coalesce(evidence->>'limit', '')) = 'anthropic_api_credits' ORDER BY id DESC LIMIT 1"
            ).fetchone()[0])

        def standing() -> tuple[str, float]:
            row = aconn.execute(
                "SELECT state, extract(epoch FROM (deadline - clock_timestamp())) FROM ticket_board.provider_quota_holds "
                "WHERE lower(coalesce(evidence->>'limit', '')) = 'anthropic_api_credits' ORDER BY id DESC LIMIT 1"
            ).fetchone()
            return str(_dec(row[0])), float(row[1])

        state_before = standing()[0]

        def hold_credits(conn: Any, role: str) -> None:
            """A refusal for used-up credits from `role`'s running pane, as quota_hold records it."""
            generation, pid, start = aconn.execute(
                "SELECT generation, process_pid, process_start_time FROM ticket_board.role_runtime_assignments "
                "WHERE role = %s", (role,)).fetchone()
            noted = _dec_json(conn.execute("SELECT ticket_board.note_provider_quota(%s, %s::jsonb)", (role, json.dumps({
                "runtime": "hermes", "generation": generation, "pid": pid, "start_time": start,
                "session": f"s-{role}", "target": f"pgu-{role}:0.0", "source": "hermes.PreToolUse",
                "observed_at": datetime.now(timezone.utc).isoformat(), "turn": f"t-{role}-refused",
                "message": EXHAUSTED_TEXT, "limit": "anthropic_api_credits",
                "grace_seconds": 60, "recheck_seconds": 14700,
            }))).fetchone()[0])
            check(noted.get("began") is True, f"{role} is held on the credits: {noted}")

        # One key serves every role: main is held on the credits as well as ops.
        with psycopg.connect(listener_url, autocommit=True) as conn:
            hold_credits(conn, "main")
            apply(conn, "exhausted")
            apply(conn, "error")
            check(notices() == [], f"exhausted and error send none: {notices()}")

            apply(conn, "auth_error")
        first = notices()
        check(len(first) == 1, f"first refusal tells the Director once: {first}")
        check("(main, ops)" in first[0][:200] and "refused" in first[0].lower() and str(key_file) in first[0]
              and "the User has to put a valid key" in first[0],
              f"notice names both roles, the refusal, the key file and what the User does: {first[0]}")
        check(history()[-1]["event"] == "credits_probe_refused", f"history names a refused key as such: {history()[-1]}")
        state_after, remaining = standing()
        check(state_after == state_before and 14500.0 <= remaining <= 14800.0,
              f"the hold and the probe timing are as for any refusal: {state_after} {remaining:.0f}s")

        # A restarted listener is a new connection and nothing carried over: the histories remember.
        with psycopg.connect(listener_url, autocommit=True) as conn:
            apply(conn, "auth_error")
            check(len(notices()) == 1, f"the same refused key is told once, across a restart: {notices()}")

            apply(conn, "exhausted")
            check(len(notices()) == 1 and history()[-1]["event"] == "credits_probe_exhausted",
                  f"exhausted is recorded as exhausted and tells nobody: {history()[-1]}")
            apply(conn, "auth_error")
            check(len(notices()) == 2, f"refused again after another answer: a second notice: {notices()}")

            apply(conn, "auth_error")
            key_file.write_text(FAKE_SECRET[:-4] + "wxyz\n", encoding="utf-8")
            apply(conn, "auth_error")
            check(len(notices()) == 3, f"refused from a changed key file: another notice: {notices()}")
            apply(conn, "auth_error")
            apply(conn, "auth_error")
            check(len(notices()) == 3, f"and only one for that key, however often it is refused: {notices()}")

            # The credits coming back is another answer: it ends the holds, and a later refusal of the same key, under
            # a new hold, is told again.
            api_credits.apply_probe_result(
                conn, {"status": "available"}, db_now=datetime.now(timezone.utc), interval=14400.0, lead=300.0,
                logger=logger)
            check(history()[-1]["event"] == "credits_refilled" and len(notices()) == 3,
                  f"the refill ends the holds and tells nobody: {history()[-1]}")
            hold_credits(conn, "main")
            apply(conn, "auth_error")
            check(len(notices()) == 4 and "(main)" in notices()[-1],
                  f"refused again after the credits came back: a new notice: {notices()}")

            payload, message, target, ticket = aconn.execute(
                "SELECT payload::text, message, target_role, ticket_id FROM ticket_board.ticket_notification_queue "
                "WHERE dedupe_key = 'api-credits-key-refused'").fetchone()
            eligibility = notification_eligibility.NotificationEligibility(
                logger=logger, ledger=None, workflow=_workflow_credit_first, decode_text=_dec)
            # The notice only hangs on its anchor, which is usually another role's ticket in work: it is the
            # Director's whatever that ticket is doing.
            eligibility._current_ticket_state = lambda _conn, _ticket: ("in_progress", "ops", False, False, False)
            check(str(_dec(target)) == "director"
                  and eligibility._notification_is_current(conn, str(_dec(ticket)), "director", str(_dec(payload))),
                  f"the queued notice is still sent to the Director: {_dec(message)}")

        everything = "\n".join(
            [*notices(), *log_lines]
            + [str(_dec(row[0])) for row in aconn.execute("SELECT history::text FROM ticket_board.provider_quota_holds")]
            + [str(_dec(row[0])) for row in aconn.execute("SELECT detail::text FROM ticket_board.notification_trace")])
        for part in (FAKE_SECRET, FAKE_SECRET[:-4] + "wxyz", "sk-ant-", "TESTSECRETKEY"):
            check(part not in everything, f"the key appears in no notice, log line or history row: {part}")


def main() -> int:
    with tempfile.TemporaryDirectory(prefix="syrd1032-") as raw_tmp:
        tmp = Path(raw_tmp)
        test_classifier_and_stubbed_probe(tmp / "probe")
        test_credential_isolation_and_claude_leak_guards(tmp / "creds")
        with temporary_cluster(prefix="syrd1032-") as cluster:
            admin = build_board(fixture, cluster, ROOT, "credits_board")
            with psycopg.connect(admin, autocommit=True) as conn:
                test_allowance_split_and_validation_parity(conn)
            test_end_to_end_exhausted_switch_probe_restore(cluster, admin, tmp / "e2e")
            listener_url = fixture.conninfo(
                cluster.socket_dir, cluster.port, "credits_board", "ticket_board_listener")
            test_refused_key_tells_director_once(admin, listener_url, tmp / "refused")
    print(f"OK: SYRD-1032 Anthropic API credits suite ({CHECKS} checks passed)")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
