"""A production-built board whose implementers' panes are switched by the real listener (SYRD-1102's suites).

Only the relaunch itself is a stand-in: it registers the pane's new runtime, as the relaunched pane does.
"""

from __future__ import annotations

import json
import sys
import time
from types import SimpleNamespace
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
for extra in (str(ROOT), str(ROOT / "tests")):
    if extra not in sys.path:
        sys.path.insert(0, extra)

import router_role_board_test as rrt  # noqa: E402
from review_trial_board import Board, Repo, check, fixture  # noqa: E402
from scripts.ticket_board import agy_usage  # noqa: E402

HAIKU, SONNET, OPUS = "claude-haiku-5-5", "claude-sonnet-5-6", "claude-opus-5-6"
CLAUDE = [HAIKU, SONNET, OPUS, "claude-fable-5-2"]
AGY = [f"gemini-4-{name}-{effort}" for name in ("helium", "neon") for effort in ("low", "medium", "high", "xhigh")] + [
    f"claude-{name}-5-5-{effort}" for name in ("sonnet", "opus") for effort in ("low", "medium", "high")]
MAX_5X = "default_claude_max_5x"


class Gate:
    """The parts of the pane gate this reads: what each pane runs, and the clock."""

    def __init__(self, busy) -> None:
        self.busy, self.role_models, self.role_efforts, self.role_identities, self.role_targets = busy, {}, {}, {}, {}
        self.state_store = SimpleNamespace(read=lambda _target: None)

    def is_working(self, target: str) -> bool:
        return target in self.busy

    def wall_clock(self) -> float:
        return time.time()


def home(root: Path, *, plan: str = MAX_5X) -> Path:
    root.mkdir(parents=True, exist_ok=True)
    (root / ".claude.json").write_text(json.dumps({"oauthAccount": {"organizationRateLimitTier": plan}} if plan else {}))
    return root


class Tries(Board):
    """`main` and `app` run Opus on Claude, each ticket in a fresh pane; `audit` runs Opus too unless said."""

    def __init__(self, cluster, name: str, repo: Repo, *, runtimes: dict | None = None, fallbacks=None, scheme: bool = True):
        self.repo, self.asked, self.resumed, self.answer = repo, [], [], None
        document = rrt.example(False)
        for role in document["roles"]:
            if role["name"] in ("main", "app"):
                role.update(runtime="claude", ephemeral=True, fallbacks=fallbacks or "ranked")
            if role["name"] in (runtimes or {}):
                role["runtime"] = runtimes[role["name"]]
        rrt.Board.__init__(self, cluster, name, document)
        self.app.commit_git_dirs, self.app.commit_git_dir = (repo.bare,), repo.bare
        self.answers = []
        self.gate = Gate(self.busy)
        for role in document["roles"]:
            self.gate.role_models[role["name"]], self.gate.role_efforts[role["name"]] = OPUS, "high"
        self.listener.activity_gate = self.gate.is_working
        self.listener.agy_models_reader = lambda: list(AGY)
        clear = self.listener.session_clear
        clear.complexity_switcher = self.switch
        clear.complexity_available_models = CLAUDE
        clear.complexity_configured_lookup = lambda _role: (OPUS, "high")
        clear.settle_seconds = lambda: 0.0
        self.draws(False)
        self.number = 100
        if scheme:
            self.set(enabled=True)

    def draws(self, tried: bool) -> None:
        self.listener.session_clear.model_try_draw = lambda: 0.0 if tried else 0.999

    def set(self, actor: str = "director", **payload) -> dict:
        fixture.TEST_WRITE_TOKEN = self.server.write_token
        try:
            return {"ok": fixture.post_json(self.base, "/api/tickets/actions/model_tries", payload, caller=actor)}
        except AssertionError as exc:
            return {"refused": str(exc)}

    def report(self) -> dict:
        return self.set()["ok"]["report"]

    def agy_left(self, gemini: float = 0.8, claude: float = 0.8, *, at: float | None = None) -> None:
        """What `agy usage` said a moment ago."""
        left = lambda name, share: agy_usage.AllowanceStatus(name, share <= 0, None, share, time.time() + 86400)  # noqa: E731
        agy_usage.tracker_for(self.gate).reading = agy_usage.UsageReading(
            time.time() if at is None else at, {"gemini": left("gemini", gemini), "claude": left("claude", claude)})

    def switch(self, **asked) -> dict:
        """The pane relaunched as asked, unless `answer` says something else."""
        self.asked.append((asked["role"], asked["runtime"], asked["model"], asked["effort"]))
        self.resumed.append(asked.get("resume_session_id", ""))
        if self.answer is not None:
            return self.answer
        self.runs(asked["role"], asked["runtime"], asked["model"], asked["effort"])
        return {"status": "applied"}

    def runs(self, role: str, runtime: str, model: str, effort: str) -> None:
        self.sql(f"UPDATE ticket_board.role_runtime_assignments SET runtime = '{runtime}' WHERE role = '{role}';")
        self.gate.role_models[role], self.gate.role_efforts[role] = model, effort

    def now_on(self, role: str) -> tuple[str, str, str]:
        runtime = self.sql(f"SELECT runtime FROM ticket_board.role_runtime_assignments WHERE role = '{role}';")
        return runtime, self.gate.role_models[role], self.gate.role_efforts[role]

    def new(self, level: int | None = 1, *, title: str = "", reason: str = "small", size: str = "") -> str:
        self.number += 1
        ticket = f"PGU-{self.number}"
        fixture.seed_postgres_ticket(self.admin, ticket, title=title or f"Fixture {ticket}", assignee="director")
        if level:
            self.sql("INSERT INTO ticket_board.ticket_complexity (ticket_id, complexity, reason, set_by) "
                     f"VALUES ('{ticket}', {level}, '{reason}', 'director'); "
                     "INSERT INTO ticket_board.ticket_complexity_history (ticket_id, complexity, reason, actor, source) "
                     f"VALUES ('{ticket}', {level}, '{reason}', 'director', 'director');")
        return ticket

    def start(self, ticket: str, role: str = "main") -> tuple[str, str, str]:
        """Routed and handed over, in place of whatever the role was at; what its pane then runs."""
        for other in self.sql(f"SELECT id FROM ticket_board.tickets WHERE assignee = '{role}' AND state = 'in_progress';").split():
            self.do(other, "cancel", "director", reason="the next one")
        self.do(ticket, "route", "director", state="in_progress", assignee=role)
        self.deliver()
        return self.now_on(role)

    def deliver(self) -> None:
        """A pane takes one notice a pass, and another ticket's may come first."""
        for _ in range(3):
            self.sql("UPDATE ticket_board.ticket_notification_queue SET next_attempt_at = clock_timestamp();")
            super().deliver()

    def decision(self, ticket: str) -> dict:
        found = self.sql(f"SELECT to_jsonb(y)::text FROM ticket_board.model_try_tickets y WHERE y.ticket_id = '{ticket}';")
        return json.loads(found) if found else {}

    def counted(self, ticket: str, role: str, *, usd: float | None = None, tokens: tuple = (1000, 5000, 200, 300), points: float | None = None) -> None:
        """What the listener's usage pass records of the role's last round."""
        self.sql(f"""DO $$ DECLARE s record; n integer; BEGIN
            SELECT * INTO s FROM ticket_board.ticket_role_sessions x WHERE x.ticket_id = '{ticket}' AND x.role = '{role}' ORDER BY x.id DESC LIMIT 1;
            SELECT count(*) INTO n FROM ticket_board.ticket_role_sessions x WHERE x.ticket_id = '{ticket}' AND x.role = '{role}';
            INSERT INTO ticket_board.ticket_token_usage (ticket_id, role, round, runtime, model, effort, input_tokens, cached_input_tokens,
                cache_write_tokens, output_tokens, total_tokens, model_calls, usage_source, allowance_bucket, rated_usd, allowance_points)
            VALUES ('{ticket}', '{role}', n, s.runtime, s.model, s.effort, {', '.join('NULL' if t is None else str(t) for t in tokens)},
                1, 7, 'test', '', {'NULL' if usd is None else usd}, {'NULL' if points is None else points})
            ON CONFLICT (ticket_id, role, round) DO NOTHING; END $$;""")

    def submit(self, ticket: str, role: str = "main") -> None:
        self.number += 1
        commit = self.repo.commit(f"{ticket}-{self.number}", self.repo.main[0], {f"{ticket}.txt": f"{self.number}\n"})
        self.do(ticket, "submit_to_audit", role, commit_hash=commit)

    def audited(self, ticket: str, usd: float | None = 0.5) -> None:
        self.handed(ticket, "audit", "claude", OPUS)
        self.counted(ticket, "audit", usd=usd)

    def finish(self, ticket: str, role: str = "main", *, usd: float | None = 5.0, points: float | None = None, audit: float | None = 0.5) -> None:
        """From the hand-over to Done, passed at the first review."""
        self.counted(ticket, role, usd=usd, points=points)
        self.submit(ticket, role)
        self.audited(ticket, audit)
        self.do(ticket, "audit_sign_off", "audit", text="ok", problems=0, review_effort="normal", needed_complexity=None)
        self.done(ticket)

    def done(self, ticket: str) -> None:
        self.do(ticket, "mark_done", "director", commit_hash=self.ticket(ticket)["commit_hash"])
        self.sql("UPDATE ticket_board.ticket_notification_state SET entered_current_state_at = clock_timestamp() - interval '1 hour' "
                 f"WHERE ticket_id = '{ticket}';")

    def settle(self, root: Path) -> int:
        """The listener's pass over what has finished."""
        import psycopg
        from scripts.ticket_board import model_tries

        with psycopg.connect(self.listener_url, autocommit=True) as conn:
            self.listener.refresh_workflow(conn)
            self.listener.__dict__.pop("_model_tries", None)
            return model_tries.run_pass(self.listener, conn, home=root)

    def told(self) -> list[str]:
        """What the Director has been sent, or is about to be."""
        return [text for target, text in self.sent if "director" in target] + self.notices()

    def notices(self, role: str = "director") -> list[str]:
        return json.loads(self.sql("SELECT coalesce(json_agg(message ORDER BY id), '[]') FROM ticket_board.ticket_notification_queue "
                                   f"WHERE target_role = '{role}';"))
