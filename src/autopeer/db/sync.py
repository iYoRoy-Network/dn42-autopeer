from __future__ import annotations

import json
import sqlite3
import time

from autopeer.db.session import JobStore, utcnow
from autopeer.domain.job import JobRecord, JobStatus


class SyncStore(JobStore):
    """The cursor and pending deployments advance in one SQLite transaction."""

    def _init(self):
        super()._init()
        with self.connect() as conn:
            conn.executescript("""
                CREATE TABLE IF NOT EXISTS sync_cursor (
                    id INTEGER PRIMARY KEY CHECK(id=1), revision TEXT NOT NULL
                );
                CREATE TABLE IF NOT EXISTS peer_sync (
                    node TEXT NOT NULL, asn INTEGER NOT NULL, desired_revision TEXT NOT NULL,
                    desired_state TEXT NOT NULL, applied_revision TEXT, job_id TEXT,
                    status TEXT NOT NULL, attempts INTEGER NOT NULL DEFAULT 0,
                    next_retry_at REAL, last_error TEXT, last_verified_at REAL,
                    PRIMARY KEY(node,asn)
                );
                CREATE INDEX IF NOT EXISTS pending_jobs ON jobs(status,created_at);
            """)

    def recover(self):
        # Only after acquiring the process-wide writer lock. A committing job
        # has a candidate SHA and must be checked against Git before replay.
        with self.connect() as conn:
            conn.execute("BEGIN IMMEDIATE")
            conn.execute("UPDATE jobs SET status='queued' WHERE status IN ('running','validating')")
            conn.execute("UPDATE peer_sync SET status='pending' WHERE status='applying'")

    def committing(self):
        with self.connect() as conn:
            row = conn.execute(
                "SELECT * FROM jobs WHERE status='committing' ORDER BY created_at LIMIT 1"
            ).fetchone()
        return self._row_to_record(row) if row else None

    def cursor(self):
        with self.connect() as conn:
            row = conn.execute("SELECT revision FROM sync_cursor").fetchone()
        return row[0] if row else None

    @staticmethod
    def _supersede(conn: sqlite3.Connection, node: str, asn: int):
        conn.execute(
            """UPDATE jobs SET status='superseded',updated_at=?, error=NULL
                    WHERE id=(SELECT job_id FROM peer_sync WHERE node=? AND asn=?)
                    AND status IN ('applying','retrying','saved')""",
            (utcnow(), node, asn),
        )

    def cancel(self, node: str, asn: int):
        with self.connect() as conn:
            conn.execute("BEGIN IMMEDIATE")
            self._supersede(conn, node, asn)
            conn.execute("DELETE FROM peer_sync WHERE node=? AND asn=?", (node, asn))

    def checkpoint(
        self,
        head: str,
        changes: dict[tuple[str, int], str],
        enabled: set[str],
        deploy: bool,
        job: JobRecord | None = None,
    ):
        with self.connect() as conn:
            conn.execute("BEGIN IMMEDIATE")
            # Retire disabled nodes atomically with the cursor, even on policy-only edits.
            for node, asn in conn.execute("SELECT node,asn FROM peer_sync").fetchall():
                if node not in enabled:
                    self._supersede(conn, node, asn)
                    conn.execute("DELETE FROM peer_sync WHERE node=? AND asn=?", (node, asn))
            for (node, asn), state in changes.items():
                owner = job if job and (node, asn) == (job.node, job.peer_asn) else None
                self._supersede(conn, node, asn)
                conn.execute(
                    """INSERT INTO peer_sync
                    (node,asn,desired_revision,desired_state,job_id,status,next_retry_at)
                    VALUES(?,?,?,?,?,?,0)
                    ON CONFLICT(node,asn) DO UPDATE SET
                    desired_revision=excluded.desired_revision,desired_state=excluded.desired_state,
                    job_id=excluded.job_id,status=excluded.status,attempts=0,next_retry_at=0,last_error=NULL""",
                    (
                        node,
                        asn,
                        head,
                        state,
                        owner.id if owner else None,
                        "pending" if deploy else "saved",
                    ),
                )
            if job:
                result = {
                    "commit_sha": job.result["candidate"],
                    "state": job.result["state"],
                    "mode": job.result["mode"],
                }
                status = (
                    JobStatus.saved if (job.node, job.peer_asn) in changes else JobStatus.superseded
                )
                conn.execute(
                    "UPDATE jobs SET status=?,result=?,updated_at=?,error=NULL WHERE id=?",
                    (status.value, json.dumps(result), utcnow(), job.id),
                )
            conn.execute("INSERT OR REPLACE INTO sync_cursor VALUES(1,?)", (head,))

    def due(self):
        with self.connect() as conn:
            row = conn.execute(
                """SELECT * FROM peer_sync WHERE status IN ('pending','retrying','synced')
                AND next_retry_at<=? ORDER BY next_retry_at,node,asn LIMIT 1""",
                (time.time(),),
            ).fetchone()
        return dict(row) if row else None

    def progress(self, item: dict, status: str, delay: float = 0, error: str | None = None):
        now = time.time()
        success = status == "synced"
        attempts = 0 if success else item["attempts"] + int(bool(error))
        with self.connect() as conn:
            conn.execute("BEGIN IMMEDIATE")
            changed = conn.execute(
                """UPDATE peer_sync SET status=?,attempts=?,last_error=?,next_retry_at=?,
                last_verified_at=CASE WHEN ? THEN ? ELSE last_verified_at END,
                applied_revision=CASE WHEN ? THEN desired_revision ELSE applied_revision END
                WHERE node=? AND asn=? AND desired_revision=?""",
                (
                    status,
                    attempts,
                    error,
                    now + delay,
                    success,
                    now,
                    success,
                    item["node"],
                    item["asn"],
                    item["desired_revision"],
                ),
            )
            if changed.rowcount and item["job_id"]:
                conn.execute(
                    """UPDATE jobs SET status=?,error=?,updated_at=? WHERE id=?
                    AND status IN ('saved','applying','retrying')""",
                    ("succeeded" if success else status, error, utcnow(), item["job_id"]),
                )

    def list_sync(self, asn: int | None):
        with self.connect() as conn:
            return [
                dict(row)
                for row in conn.execute(
                    "SELECT * FROM peer_sync WHERE ? IS NULL OR asn=? ORDER BY node,asn", (asn, asn)
                )
            ]

    def retry(self, node: str, asn: int) -> bool:
        with self.connect() as conn:
            return bool(
                conn.execute(
                    "UPDATE peer_sync SET next_retry_at=0 WHERE node=? AND asn=? AND status='retrying'",
                    (node, asn),
                ).rowcount
            )
