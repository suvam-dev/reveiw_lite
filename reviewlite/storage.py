import json
import sqlite3
from contextlib import contextmanager
from pathlib import Path
from time import time
from uuid import uuid4

from reviewlite.github.webhooks import REVIEW_ACTIONS, InstallationEvent, PullEvent

SCHEMA = """
CREATE TABLE IF NOT EXISTS installations (
    id INTEGER PRIMARY KEY, active INTEGER NOT NULL
);
CREATE TABLE IF NOT EXISTS installation_dispatch (
    installation_id INTEGER PRIMARY KEY, started REAL NOT NULL
);
CREATE TABLE IF NOT EXISTS repository_policies (
    installation_id INTEGER, repository_id INTEGER,
    private_opt_in INTEGER NOT NULL DEFAULT 0,
    auto_publish INTEGER NOT NULL DEFAULT 0,
    version INTEGER NOT NULL DEFAULT 1, consent TEXT,
    PRIMARY KEY (installation_id, repository_id)
);
CREATE TABLE IF NOT EXISTS deliveries (
    id TEXT PRIMARY KEY, event TEXT NOT NULL, received REAL NOT NULL
);
CREATE TABLE IF NOT EXISTS review_jobs (
    id TEXT PRIMARY KEY,
    installation_id INTEGER NOT NULL, repository_id INTEGER NOT NULL,
    owner TEXT NOT NULL, repo TEXT NOT NULL, number INTEGER NOT NULL,
    base_sha TEXT NOT NULL, head_sha TEXT NOT NULL, policy_version INTEGER NOT NULL,
    status TEXT NOT NULL, attempts INTEGER NOT NULL DEFAULT 0,
    created REAL NOT NULL, lease REAL, report TEXT, review_id INTEGER,
    UNIQUE (installation_id, repository_id, number, head_sha, policy_version)
);
CREATE INDEX IF NOT EXISTS review_jobs_queue ON review_jobs (status, created);
CREATE TABLE IF NOT EXISTS usage_events (
    job_id TEXT NOT NULL, model TEXT NOT NULL, usage TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS usage_events_jobid ON usage_events (job_id);
"""


class Store:
    def __init__(self, path: Path):
        self.path = path

    @contextmanager
    def connect(self):
        db = sqlite3.connect(self.path, timeout=3)
        db.row_factory = sqlite3.Row
        try:
            with db:
                yield db
        finally:
            db.close()

    def initialize(self):
        self.path.parent.mkdir(parents=True, exist_ok=True)
        with self.connect() as db:
            db.execute("PRAGMA journal_mode=WAL")
            db.executescript(SCHEMA)
        self.prune()

    def record(
        self,
        delivery: str,
        event: str,
        payload: PullEvent | InstallationEvent | None,
        allow_pr_events: bool = True,
        max_prs_per_account: int = 15,
    ):
        with self.connect() as db:
            inserted = db.execute(
                "INSERT OR IGNORE INTO deliveries VALUES (?, ?, ?)",
                (delivery, event, time()),
            ).rowcount
            if not inserted:
                return "duplicate"
            if isinstance(payload, InstallationEvent):
                self._installation(db, payload)
            if isinstance(payload, PullEvent):
                return self._enqueue(
                    db,
                    payload,
                    allow_pr_events=allow_pr_events,
                    max_prs_per_account=max_prs_per_account,
                )
            return "accepted"

    def _installation(self, db, event: InstallationEvent):
        if event.action not in {"created", "unsuspend", "deleted", "suspend"}:
            return
        installation = event.installation.id
        active = event.action in {"created", "unsuspend"}
        db.execute(
            "INSERT INTO installations VALUES (?, ?) ON CONFLICT(id) DO UPDATE SET active=excluded.active",
            (installation, active),
        )
        if not active:
            db.execute(
                "UPDATE review_jobs SET status='cancelled' WHERE installation_id=? AND status IN ('queued','running')",
                (installation,),
            )
        if event.action == "deleted":
            db.execute(
                "DELETE FROM usage_events WHERE job_id IN (SELECT id FROM review_jobs WHERE installation_id=?)",
                (installation,),
            )
            db.execute(
                "DELETE FROM review_jobs WHERE installation_id=?", (installation,)
            )
            db.execute(
                "DELETE FROM installation_dispatch WHERE installation_id=?",
                (installation,),
            )
            db.execute(
                "DELETE FROM repository_policies WHERE installation_id=?",
                (installation,),
            )

    def _enqueue(
        self,
        db,
        event: PullEvent,
        allow_pr_events: bool = True,
        max_prs_per_account: int = 15,
    ):
        repo = event.repository
        pr = event.pull_request
        scope = (event.installation.id, repo.id, pr.number)
        if event.action == "closed":
            db.execute(
                """UPDATE review_jobs SET status='cancelled'
                WHERE installation_id=? AND repository_id=? AND number=? AND status IN ('queued','running')""",
                scope,
            )
            return "cancelled"
        manual = event.action == "manual_trigger"
        if (
            (not manual and (not allow_pr_events or event.action not in REVIEW_ACTIONS))
            or pr.draft
            or pr.state != "open"
        ):
            return "ignored"
        db.execute("INSERT OR IGNORE INTO installations VALUES (?, 1)", (scope[0],))
        if not db.execute(
            "SELECT active FROM installations WHERE id=?", (scope[0],)
        ).fetchone()[0]:
            return "ignored"
        counted_states = "('queued', 'running', 'completed', 'partial')"
        already_counted = db.execute(
            f"""SELECT 1 FROM review_jobs
            WHERE installation_id=? AND repository_id=? AND number=? AND status IN {counted_states}
            LIMIT 1""",
            scope,
        ).fetchone()
        if not already_counted:
            used = db.execute(
                f"""SELECT COUNT(DISTINCT repository_id || ':' || number) FROM review_jobs
                WHERE installation_id=? AND status IN {counted_states}""",
                (scope[0],),
            ).fetchone()[0]
            if used >= max_prs_per_account:
                return "limit_reached"
        policy = db.execute(
            "SELECT version FROM repository_policies WHERE installation_id=? AND repository_id=?",
            scope[:2],
        ).fetchone()
        policy_version = policy["version"] if policy else 1
        now = time()
        if manual:
            existing = db.execute(
                """SELECT id, status FROM review_jobs
                WHERE installation_id=? AND repository_id=? AND number=? AND head_sha=? AND policy_version=?""",
                (*scope, pr.head.sha, policy_version),
            ).fetchone()
            if existing:
                if existing["status"] in ("queued", "running"):
                    return "duplicate"
                db.execute(
                    """UPDATE review_jobs
                    SET base_sha=?, status='queued', attempts=0, lease=NULL, created=?, report=NULL, review_id=NULL
                    WHERE id=?""",
                    (pr.base.sha, now, existing["id"]),
                )
                return "queued"
        inserted = db.execute(
            """INSERT OR IGNORE INTO review_jobs
            (id, installation_id, repository_id, number, owner, repo, base_sha, head_sha,
             policy_version, status, created) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, 'queued', ?)""",
            (
                uuid4().hex,
                *scope,
                repo.owner.login,
                repo.name,
                pr.base.sha,
                pr.head.sha,
                policy_version,
                now,
            ),
        ).rowcount
        return "queued" if inserted else "duplicate"

    def claim(self):
        now = time()
        with self.connect() as db:
            db.execute("BEGIN IMMEDIATE")
            db.execute(
                """UPDATE review_jobs SET status=CASE WHEN attempts < 3 THEN 'queued' ELSE 'failed' END
                WHERE status='running' AND lease < ?""",
                (now,),
            )
            job = db.execute(
                """UPDATE review_jobs SET status='running', attempts=attempts+1, lease=?
                WHERE id=(SELECT j.id FROM review_jobs j JOIN installations i ON i.id=j.installation_id
                          LEFT JOIN installation_dispatch d ON d.installation_id=j.installation_id
                          WHERE j.status='queued' AND i.active AND COALESCE(d.started,0) <= ?
                          ORDER BY j.created LIMIT 1)
                RETURNING *""",
                (now + 180, now - 5),
            ).fetchone()
            if job:
                db.execute(
                    """INSERT INTO installation_dispatch VALUES (?, ?)
                    ON CONFLICT(installation_id) DO UPDATE SET started=excluded.started""",
                    (job["installation_id"], now),
                )
            return job

    def policy(self, job):
        with self.connect() as db:
            return db.execute(
                """SELECT i.active, COALESCE(p.version, 1) AS version,
                COALESCE(p.private_opt_in, 0) AS private_opt_in,
                COALESCE(p.auto_publish, 0) AS auto_publish, p.consent, j.status
                FROM review_jobs j JOIN installations i ON i.id=j.installation_id
                LEFT JOIN repository_policies p ON p.installation_id=j.installation_id
                AND p.repository_id=j.repository_id WHERE j.id=?""",
                (job["id"],),
            ).fetchone()

    def finish(self, job, status, report=None, review_id=None, usage=()):
        with self.connect() as db:
            db.execute(
                """UPDATE review_jobs SET status=?, report=?, review_id=?, lease=NULL
                WHERE id=? AND status='running' AND attempts=?""",
                (status, report, review_id, job["id"], job["attempts"]),
            )

            if (
                usage
                and db.execute(
                    "SELECT 1 FROM review_jobs WHERE id=?", (job["id"],)
                ).fetchone()
            ):
                db.executemany(
                    "INSERT INTO usage_events VALUES (?, ?, ?)",
                    [(job["id"], event["model"], json.dumps(event)) for event in usage],
                )

    def set_policy(
        self,
        installation: int,
        repository: int,
        private: bool,
        publish: bool,
        consent: str,
    ):
        with self.connect() as db:
            db.execute(
                """INSERT INTO repository_policies
                    (installation_id, repository_id, private_opt_in, auto_publish, consent, version)
                VALUES (?, ?, ?, ?, ?, 2)
                ON CONFLICT (installation_id, repository_id) DO UPDATE SET
                    private_opt_in=excluded.private_opt_in, auto_publish=excluded.auto_publish,
                    consent=excluded.consent, version=repository_policies.version+1""",
                (installation, repository, private, publish, consent),
            )

    def repository_policy(self, installation_id: int, repository_id: int):
        with self.connect() as db:
            return db.execute(
                """SELECT p.*, COALESCE(i.active, 1) AS active
                FROM repository_policies p LEFT JOIN installations i ON i.id=p.installation_id
                WHERE p.installation_id=? AND p.repository_id=?""",
                (installation_id, repository_id),
            ).fetchone()

    def report(self, job_id: str):
        with self.connect() as db:
            result = db.execute(
                "SELECT id, status, attempts, report, review_id FROM review_jobs WHERE id=?",
                (job_id,),
            ).fetchone()
            if result is None:
                return None
            summary = dict(result)
            summary["report"] = (
                json.loads(summary["report"]) if summary["report"] else None
            )
            summary["usage"] = [
                json.loads(row["usage"])
                for row in db.execute(
                    "SELECT usage FROM usage_events WHERE job_id=?", (job_id,)
                )
            ]
            return summary

    def policies(self) -> list[dict]:
        with self.connect() as db:
            return [
                dict(row)
                for row in db.execute(
                    "SELECT installation_id, repository_id, private_opt_in, auto_publish FROM repository_policies"
                )
            ]

    def recent_jobs(self, limit: int = 20) -> list[dict]:
        with self.connect() as db:
            rows = db.execute(
                """SELECT id, installation_id, repository_id, owner, repo, number,
                          head_sha, status, report, review_id, created
                   FROM review_jobs ORDER BY created DESC LIMIT ?""",
                (limit,),
            ).fetchall()
            out = []
            for row in rows:
                item = dict(row)
                item["report"] = json.loads(item["report"]) if item["report"] else None
                out.append(item)
            return out

    def prune(self):
        cutoff = time() - 30 * 86400
        old_jobs = "SELECT id FROM review_jobs WHERE created < ? AND status NOT IN ('queued','running')"
        with self.connect() as db:
            db.execute("DELETE FROM deliveries WHERE received < ?", (cutoff,))
            db.execute(
                f"DELETE FROM usage_events WHERE job_id IN ({old_jobs})", (cutoff,)
            )
            db.execute(f"DELETE FROM review_jobs WHERE id IN ({old_jobs})", (cutoff,))
