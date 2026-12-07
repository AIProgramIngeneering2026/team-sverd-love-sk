import json
import threading
import time
from collections import deque
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import pytest
from bookscout.adapters.open_library import CatalogError, OpenLibraryAdapter


@pytest.fixture
def fake():
    class Fake:
        replies = deque()
        requests = []
    class Handler(BaseHTTPRequestHandler):
        def do_GET(self):
            Fake.requests.append(self.path)
            status, content_type, body, delay = Fake.replies.popleft()
            time.sleep(delay)
            self.send_response(status)
            if content_type is not None:
                self.send_header('Content-Type', content_type)
            self.end_headers()
            try:
                self.wfile.write(json.dumps(body).encode())
            except (BrokenPipeError, ConnectionResetError):
                pass
        def log_message(self, *args):
            pass
    server = ThreadingHTTPServer(('127.0.0.1', 0), Handler)
    thread = threading.Thread(target=server.serve_forever, kwargs={'poll_interval': .01}, daemon=True)
    thread.start()
    Fake.url = f'http://127.0.0.1:{server.server_port}'
    try:
        yield Fake
    finally:
        server.shutdown()
        server.server_close()
        thread.join()


OK = (200, 'application/json; charset=utf-8', {'docs': [{'title': 'Dune'}]}, 0)


def test_success(fake):
    fake.replies.append(OK)
    assert OpenLibraryAdapter(fake.url).search(title='Dune') == [{'title': 'Dune'}]
    assert fake.requests == ['/search.json?title=Dune']


@pytest.mark.parametrize('status,header', [(200, 'text/plain'), (200, None), (201, 'application/json')])
def test_readable_body_wrong_contract(fake, status, header):
    fake.replies.append((status, header, OK[2], 0))
    with pytest.raises(CatalogError, match='Unexpected') as exc:
        OpenLibraryAdapter(fake.url).search(title='Dune')
    assert exc.value.code == 'STORE_RESPONSE_INVALID'
    assert len(fake.requests) == 1


def test_blank_title_regression(fake):
    fake.replies.append((200, 'application/json', {'docs': [{'title': ' '}]}, 0))
    with pytest.raises(CatalogError) as exc:
        OpenLibraryAdapter(fake.url).search(title='Dune')
    assert exc.value.code == 'STORE_RESPONSE_INVALID'


def test_retry_success(fake):
    fake.replies.extend([(503, 'application/json', {}, 0), OK])
    assert OpenLibraryAdapter(fake.url).search(title='Dune') == [{'title': 'Dune'}]
    assert len(fake.requests) == 2


def test_permanent_failure_no_retry(fake):
    fake.replies.append((400, 'application/json', {}, 0))
    with pytest.raises(CatalogError):
        OpenLibraryAdapter(fake.url).search(title='Dune')
    assert len(fake.requests) == 1


def test_attempt_limit(fake):
    fake.replies.extend([(503, 'application/json', {}, 0)] * 3)
    with pytest.raises(CatalogError) as exc:
        OpenLibraryAdapter(fake.url).search(title='Dune')
    assert exc.value.code == 'STORE_UNAVAILABLE'
    assert len(fake.requests) == 3


def test_attempt_timeout(fake):
    fake.replies.append((200, 'application/json', OK[2], .5))
    with pytest.raises(CatalogError) as exc:
        OpenLibraryAdapter(fake.url, attempt_timeout=.1, max_attempts=1).search(title='Dune')
    assert exc.value.code == 'STORE_TIMEOUT'


def test_total_deadline(fake):
    fake.replies.extend([(200, 'application/json', OK[2], .5)] * 3)
    with pytest.raises(CatalogError) as exc:
        OpenLibraryAdapter(fake.url, attempt_timeout=.2, total_timeout=.3, retry_delay=.5).search(title='Dune')
    assert exc.value.code == 'STORE_TIMEOUT'
    assert len(fake.requests) == 1


@pytest.fixture
def project(fake, tmp_path, monkeypatch):
    from fastapi.testclient import TestClient
    from bookscout.api import create_app
    from bookscout.sqlite_repository import migrate, SQLiteJobRepository
    from bookscout.app import build_dispatcher
    monkeypatch.delenv('BOOKSCOUT_CATALOG_MODE', raising=False)
    monkeypatch.setenv('BOOKSCOUT_CATALOG_URL', fake.url)
    path = tmp_path / 'jobs.sqlite3'
    migrate(path)
    repo = SQLiteJobRepository(path)
    def run(**policy):
        dispatcher = build_dispatcher(repo, catalog_adapter=OpenLibraryAdapter(**policy)) if policy else None
        with TestClient(create_app(database_path=str(path), token='test-token', dispatcher=dispatcher)) as client:
            headers = {'Authorization': 'Bearer test-token', 'Idempotency-Key': 'practice6-key'}
            response = client.post('/jobs', headers=headers, json={'operation': 'books.search', 'parameters': {'isbn': '9785170900008'}})
            job, = repo.list_all()
            state = client.get(f'/jobs/{job.id}', headers=headers)
            assert state.status_code == 200
            assert state.json()['state'] == job.state.value
            return response, job
    return run


def test_project_success(fake, project):
    fake.replies.append(OK)
    response, job = project()
    assert response.status_code == 201
    assert job.state.value == 'SUCCEEDED'
    assert job.result['offers'][0]['title'] == 'Dune'
    assert fake.requests == ['/search.json?isbn=9785170900008']


@pytest.mark.parametrize('status,header', [(200, 'text/plain'), (200, None), (201, 'application/json')])
def test_project_wrong_contract(fake, project, status, header):
    fake.replies.append((status, header, OK[2], 0))
    response, job = project()
    assert response.status_code == 502
    assert response.json()['error']['code'] == 'store_response_invalid'
    assert job.state.value == 'FAILED'
    assert len(fake.requests) == 1


def test_project_blank_title_regression(fake, project):
    fake.replies.append((200, 'application/json', {'docs': [{'title': ' '}]}, 0))
    response, job = project()
    assert response.status_code == 502
    assert job.state.value == 'FAILED'
    assert job.error_code == 'STORE_RESPONSE_INVALID'
    assert len(fake.requests) == 1


def test_project_timeout(fake, project):
    fake.replies.extend([(200, 'application/json', OK[2], .8)] * 3)
    start = time.monotonic()
    response, job = project(attempt_timeout=.1, total_timeout=.25, retry_delay=.2)
    assert time.monotonic() - start < 1.5
    assert response.status_code == 504
    assert job.state.value == 'FAILED'
    assert job.error_code == 'STORE_TIMEOUT'
    assert len(fake.requests) == 1


def test_project_retry(fake, project):
    fake.replies.extend([(503, 'application/json', {}, 0), OK])
    response, job = project()
    assert response.status_code == 201
    assert job.state.value == 'SUCCEEDED'
    assert len(fake.requests) == 2


def test_project_no_retry(fake, project):
    fake.replies.append((400, 'application/json', {}, 0))
    response, job = project()
    assert response.status_code == 502
    assert job.state.value == 'FAILED'
    assert len(fake.requests) == 1


def test_project_empty_catalog(fake, project):
    fake.replies.append((200, 'application/json', {'docs': []}, 0))
    response, job = project()
    assert response.status_code == 404
    assert job.error_code == 'BOOK_NOT_FOUND'
    assert len(fake.requests) == 1
