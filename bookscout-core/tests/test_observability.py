import json
import logging
import pytest
from fastapi.testclient import TestClient
from bookscout.api import create_app
from bookscout.app import build_dispatcher
from bookscout.tools.builtin import DemoCatalogAdapter
from bookscout.core.repository import InMemoryJobRepository
from test_open_library_contract import fake, OK
from bookscout.adapters.open_library import OpenLibraryAdapter


@pytest.mark.parametrize("failed", [False, True])
def test_job_events(fake, caplog, failed):
    fake.replies.extend(
        [(503, "application/json", {}, 0)] * 3
        if failed else [OK]
    )

    secret = "artificial-secret-do-not-log"

    repo = InMemoryJobRepository()
    dispatcher = build_dispatcher(
        repo,
        catalog_adapter=OpenLibraryAdapter(fake.url),
    )

    with caplog.at_level(
        logging.INFO,
        logger="bookscout.events",
    ), TestClient(
        create_app(dispatcher=dispatcher, token=secret)
    ) as client:

        caplog.clear()

        headers = {
            "Authorization": f"Bearer {secret}",
            "Idempotency-Key": secret,
        }

        response = client.post(
            "/jobs",
            headers=headers,
            json={
                "operation": "books.search",
                "parameters": {
                    "isbn": "9785170900008"
                },
            },
        )

        assert response.status_code == (503 if failed else 201)

        job, = repo.list_all()

        status = client.get(
            "/jobs/" + job.id,
            headers=headers,
        )

        assert status.status_code == 200

        first = response.headers["X-Correlation-ID"]
        second = status.headers["X-Correlation-ID"]

        assert first != second

        all_events = [
            json.loads(record.message)
            for record in caplog.records
            if record.name == "bookscout.events"
        ]

        # Проверяем только события двух тестируемых запросов.
        events = [
            event
            for event in all_events
            if event.get("correlation_id") in {first, second}
        ]

        assert [e["event"] for e in events] == [
            "job.started",
            "job.finished",
            "http.completed",
            "http.completed",
        ], events

        assert all(e["job_id"] == job.id for e in events)

        assert all(
            e["correlation_id"] == first
            for e in events[:3]
        )

        assert events[-1]["correlation_id"] == second

        assert events[1]["outcome"] == (
            "FAILED" if failed else "SUCCEEDED"
        )

        assert events[1]["error_code"] == (
            "STORE_UNAVAILABLE" if failed else None
        )

        assert job.request_id == first

        # Секреты проверяем во всём журнале,
        # а не только в отфильтрованных событиях.
        assert secret not in caplog.text
        assert "9785170900008" not in caplog.text

        assert len(fake.requests) == (3 if failed else 1)

        if failed:
            print(
                "\n".join(
                    json.dumps(e) for e in events
                )
            )


def test_health_independent(monkeypatch):
    repo=InMemoryJobRepository()
    app=create_app(dispatcher=build_dispatcher(repo,catalog_adapter=DemoCatalogAdapter()),token='demo')
    with TestClient(app) as client:
        assert client.get('/health/ready').status_code==200
        def unavailable(): raise OSError('secret')
        monkeypatch.setattr(repo,'check_ready',unavailable)
        assert client.get('/health/ready').status_code==503
        assert client.get('/health/live').status_code==200
        monkeypatch.undo()
        assert client.get('/health/ready').status_code==200


def test_sqlite_readiness_and_secret_body(tmp_path, caplog):
    from bookscout.sqlite_repository import migrate, SQLiteJobRepository
    path=tmp_path/'health.sqlite3'; migrate(path)
    repo=SQLiteJobRepository(path)
    app=create_app(dispatcher=build_dispatcher(repo,catalog_adapter=DemoCatalogAdapter()),token='demo')
    with caplog.at_level(logging.INFO,logger='bookscout.events'), TestClient(app) as client:
        assert client.get('/health/ready').status_code==200
        response=client.post('/jobs',headers={'Authorization':'Bearer demo','Idempotency-Key':'secret-key-123'},json={'operation':'secret-document-content','parameters':{'document':'secret-document-content'}})
        assert response.status_code==422
        assert 'secret-document-content' not in caplog.text
        path.unlink()
        assert client.get('/health/ready').status_code==503
        assert client.get('/health/live').status_code==200
