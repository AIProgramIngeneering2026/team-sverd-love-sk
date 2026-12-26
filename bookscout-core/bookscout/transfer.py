"""Offline, atomic SQLite -> empty PostgreSQL transfer, preserving history and keys."""
import argparse
import os
import sqlite3
from pathlib import Path
from contextlib import closing
from bookscout.postgres_repository import PostgresJobRepository, migrate


def transfer(source, dsn):
    migrate(dsn)
    with closing(sqlite3.connect(Path(source).resolve().as_uri()+'?mode=ro', uri=True)) as src:
        src.execute('BEGIN')
        with PostgresJobRepository(dsn)._connect() as dst:
            dst.execute('LOCK TABLE jobs, job_events, job_proposals IN ACCESS EXCLUSIVE MODE')
            if dst.execute('SELECT 1 FROM jobs LIMIT 1').fetchone():
                raise ValueError('Target must be empty')
            tables = [('jobs','id,request_id,state,result_json,error_code,error_message,created_at,updated_at,idempotency_key,request_hash'),('job_events','id,job_id,from_state,to_state,occurred_at,error_code,result_json')]
            if src.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='job_proposals'").fetchone():
                tables.append(('job_proposals','id,job_id,proposal_json,created_at,choice,comment,decided_at'))
            for table, columns in tables:
                placeholders=','.join(['%s']*len(columns.split(',')))
                for row in src.execute(f'SELECT {columns} FROM {table}'):
                    dst.execute(f'INSERT INTO {table} ({columns}) VALUES ({placeholders})',row)
            dst.execute("SELECT setval(pg_get_serial_sequence('job_events','id'), COALESCE(MAX(id),1), MAX(id) IS NOT NULL) FROM job_events")


if __name__ == '__main__':
    parser=argparse.ArgumentParser()
    parser.add_argument('source')
    transfer(parser.parse_args().source, os.environ['BOOKSCOUT_DATABASE_URL'])
