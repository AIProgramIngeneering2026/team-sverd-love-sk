"""SQL adapters for proposal audit data; atomic INSERT and decision CAS."""
from contextlib import contextmanager
import json

from bookscout.core.analysis import decision_conflict, proposal_missing, utc_stamp
from bookscout.sqlite_repository import SQLiteJobRepository
from bookscout.postgres_repository import PostgresJobRepository
from bookscout.core.repository import InMemoryJobRepository
from bookscout.core.analysis import InMemoryProposalRepository


def _view(row):
    decision = None
    status = "pending"
    if row["choice"] is not None:
        decision = {key: row[key] for key in ("choice", "comment", "decided_at")}
        status = "accepted" if row["choice"] == "accept" else "rejected"
    return {"proposal_id": row["id"], "job_id": row["job_id"], "proposal": json.loads(row["proposal_json"]),
            "created_at": row["created_at"], "status": status, "decision": decision}


class SQLProposalRepository:
    def __init__(self, jobs):
        self.jobs = jobs
        self.sqlite = isinstance(jobs, SQLiteJobRepository)

    @contextmanager
    def _transaction(self, *, write=False):
        if self.sqlite:
            conn = self.jobs._connect()
            try:
                if write:
                    conn.execute("BEGIN IMMEDIATE")
                yield conn
                conn.commit()
            except Exception:
                conn.rollback()
                raise
            finally:
                conn.close()
        else:
            with self.jobs._connect() as conn:
                yield conn

    def _execute(self, conn, sql, args):
        return conn.execute(sql if self.sqlite else sql.replace("?", "%s"), args)

    def get_for_job(self, job_id):
        with self._transaction() as conn:
            row = self._execute(conn, "SELECT * FROM job_proposals WHERE job_id=?", (job_id,)).fetchone()
            return _view(row) if row else None

    def create_or_get(self, proposal):
        with self._transaction(write=True) as conn:
            self._execute(conn, """INSERT INTO job_proposals(id,job_id,proposal_json,created_at)
                VALUES (?,?,?,?) ON CONFLICT(job_id) DO NOTHING""",
                (proposal["proposal_id"], proposal["job_id"], json.dumps(proposal["proposal"], ensure_ascii=False),
                 proposal["created_at"]))
            # PostgreSQL READ COMMITTED: the next statement sees the committed
            # winner after INSERT waits on a unique-key conflict.
            row = self._execute(conn, "SELECT * FROM job_proposals WHERE job_id=?", (proposal["job_id"],)).fetchone()
            return _view(row)

    def decide(self, proposal_id, choice, comment):
        with self._transaction(write=True) as conn:
            self._execute(conn, """UPDATE job_proposals SET choice=?,comment=?,decided_at=?
                WHERE id=? AND choice IS NULL""", (choice, comment, utc_stamp(), proposal_id))
            row = self._execute(conn, "SELECT * FROM job_proposals WHERE id=?", (proposal_id,)).fetchone()
            if row is None:
                raise proposal_missing()
            if (row["choice"], row["comment"]) != (choice, comment):
                raise decision_conflict()
            return _view(row)


def proposal_repository_for(jobs):
    if isinstance(jobs, (SQLiteJobRepository, PostgresJobRepository)):
        return SQLProposalRepository(jobs)
    if isinstance(jobs, InMemoryJobRepository):
        return InMemoryProposalRepository()
    raise TypeError("An explicit ProposalRepository is required for this JobRepository")
