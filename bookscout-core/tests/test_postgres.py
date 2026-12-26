"""Run against a dedicated EMPTY disposable PostgreSQL database only."""
import os
import pytest
from fastapi.testclient import TestClient
from bookscout.api import create_app
from bookscout.app import build_dispatcher
from bookscout.tools.builtin import DemoCatalogAdapter
from bookscout.sqlite_repository import SQLiteJobRepository, migrate as sqlite_migrate
from bookscout.postgres_repository import PostgresJobRepository, migrate
from bookscout.transfer import transfer


def test_transfer_and_postgres(tmp_path):
    dsn=os.getenv('BOOKSCOUT_TEST_DATABASE_URL')
    if not dsn:
        pytest.skip('Dedicated PostgreSQL test database not configured')
    migrate(dsn)
    repo=PostgresJobRepository(dsn)
    assert not repo.list_all(), 'Use a fresh disposable database'
    path=tmp_path/'old.sqlite3'; sqlite_migrate(path)
    old=SQLiteJobRepository(path)
    payload={'isbn':'9785170900008'}
    job=build_dispatcher(old,catalog_adapter=DemoCatalogAdapter()).dispatch('books.search',payload,idempotency_key='old-key',request_hash='old-hash')
    with TestClient(create_app(dispatcher=build_dispatcher(old,catalog_adapter=DemoCatalogAdapter()),token='demo')) as client:
        headers={'Authorization':'Bearer demo'}
        proposal=client.post('/jobs/'+job.id+'/analysis',headers=headers).json()
        saved=client.put('/proposals/'+proposal['proposal_id']+'/decision',headers=headers,
                         json={'choice':'accept','comment':'Review manually'}).json()
        assert saved['status']=='accepted'
    transfer(path,dsn)
    assert repo.get(job.id).result==job.result
    assert repo.history(job.id)==old.history(job.id)
    assert repo.get_by_idempotency_key('old-key','old-hash').id==job.id
    app=create_app(dispatcher=build_dispatcher(repo,catalog_adapter=DemoCatalogAdapter()),token='demo')
    with TestClient(app) as client:
        headers={'Authorization':'Bearer demo','Idempotency-Key':'new-key-123'}
        assert client.get('/health/ready').status_code==200
        assert client.get('/jobs/'+job.id,headers=headers).json()['state']=='SUCCEEDED'
        assert client.get('/jobs/'+job.id+'/analysis',headers=headers).json()['analysis']==saved
        first=client.post('/jobs',headers=headers,json={'operation':'books.search','parameters':payload})
        second=client.post('/jobs',headers=headers,json={'operation':'books.search','parameters':payload})
        assert first.status_code==201 and first.json()==second.json()
        assert len(repo.list_all())==2
