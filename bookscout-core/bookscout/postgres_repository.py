"""PostgreSQL adapter, one transaction/connection per operation."""
from pathlib import Path
from datetime import datetime, timezone
from bookscout.sqlite_repository import _job_from_row, _json
from bookscout.core.errors import IdempotencyConflict


class PostgresJobRepository:
    def __init__(self, dsn):
        self.dsn = dsn

    def _connect(self):
        import psycopg
        from psycopg.rows import dict_row
        return psycopg.connect(self.dsn, connect_timeout=3, row_factory=dict_row,
                               options='-c statement_timeout=3000 -c lock_timeout=3000')

    def check_ready(self):
        with self._connect() as conn:
            conn.execute('SELECT id FROM jobs LIMIT 1')
            conn.execute('SELECT id FROM job_events LIMIT 1')
            conn.execute('SELECT id FROM job_proposals LIMIT 1')

    def add(self, job):
        self.create_or_get(job, None, None)

    @staticmethod
    def _existing(row, request_hash):
        if row['request_hash'] != request_hash:
            raise IdempotencyConflict('Idempotency-Key уже использован с другим телом запроса', field='Idempotency-Key')
        return _job_from_row(row)

    def create_or_get(self, job, idempotency_key, request_hash):
        with self._connect() as conn:
            row = conn.execute('''INSERT INTO jobs
                (id,request_id,state,created_at,updated_at,idempotency_key,request_hash)
                VALUES (%s,%s,%s,%s,%s,%s,%s)
                ON CONFLICT (idempotency_key) DO NOTHING RETURNING id''',
                (job.id,job.request_id,job.state.value,job.created_at.isoformat(),
                 job.updated_at.isoformat(),idempotency_key,request_hash)).fetchone()
            if row is None:
                existing = conn.execute('SELECT * FROM jobs WHERE idempotency_key=%s', (idempotency_key,)).fetchone()
                return self._existing(existing, request_hash), False
            conn.execute('INSERT INTO job_events(job_id,to_state,occurred_at) VALUES (%s,%s,%s)',
                         (job.id,job.state.value,job.created_at.isoformat()))
            return job, True

    def save(self, job):
        with self._connect() as conn:
            old = conn.execute('SELECT * FROM jobs WHERE id=%s FOR UPDATE',(job.id,)).fetchone()
            if old is None:
                raise KeyError(job.id)
            result = _json(job.result)
            conn.execute('UPDATE jobs SET state=%s,result_json=%s,error_code=%s,error_message=%s,updated_at=%s WHERE id=%s',
                         (job.state.value,result,job.error_code,job.error_message,job.updated_at.isoformat(),job.id))
            if (old['state'],old['result_json'],old['error_code']) != (job.state.value,result,job.error_code):
                conn.execute('INSERT INTO job_events(job_id,from_state,to_state,occurred_at,error_code,result_json) VALUES (%s,%s,%s,%s,%s,%s)',
                             (job.id,old['state'],job.state.value,job.updated_at.isoformat(),job.error_code,result))

    def get_by_idempotency_key(self,key,request_hash):
        with self._connect() as conn:
            row=conn.execute('SELECT * FROM jobs WHERE idempotency_key=%s',(key,)).fetchone()
            return self._existing(row,request_hash) if row else None

    def get(self,job_id):
        with self._connect() as conn:
            row=conn.execute('SELECT * FROM jobs WHERE id=%s',(job_id,)).fetchone()
            return _job_from_row(row) if row else None

    def list_all(self):
        with self._connect() as conn:
            return [_job_from_row(row) for row in conn.execute('SELECT * FROM jobs ORDER BY created_at,id')]

    def history(self,job_id):
        with self._connect() as conn:
            return list(conn.execute('SELECT * FROM job_events WHERE job_id=%s ORDER BY id',(job_id,)))


def migrate(dsn, migrations_dir=None):
    with PostgresJobRepository(dsn)._connect() as conn:
        conn.execute('SELECT pg_advisory_xact_lock(71001)')
        conn.execute('CREATE TABLE IF NOT EXISTS schema_migrations(version TEXT PRIMARY KEY, applied_at TEXT NOT NULL)')
        for path in sorted((Path(migrations_dir) if migrations_dir else Path(__file__).with_name('postgres_migrations')).glob('*.sql')):
            if not conn.execute('SELECT 1 FROM schema_migrations WHERE version=%s',(path.name,)).fetchone():
                conn.execute(path.read_text())
                conn.execute('INSERT INTO schema_migrations VALUES (%s,%s)',(path.name,datetime.now(timezone.utc).isoformat()))
