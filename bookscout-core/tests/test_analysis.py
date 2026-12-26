"""Practice 8: operator HTTP contract, real persistence and adversarial Tool."""
from concurrent.futures import ThreadPoolExecutor
from copy import deepcopy
import json
import logging
import os
from pathlib import Path
import shutil
from threading import Barrier
from uuid import uuid4

import pytest
from fastapi.testclient import TestClient

from bookscout.adapters.open_library import CatalogError
from bookscout.api import create_app
from bookscout.app import build_dispatcher
from bookscout.core.contracts import ToolError, ToolResult
from bookscout.core.job import Job
from bookscout.core.repository import InMemoryJobRepository
from bookscout.postgres_repository import PostgresJobRepository, migrate as pg_migrate
from bookscout.sqlite_repository import SQLiteJobRepository, migrate as sqlite_migrate
from bookscout.tools.mock_analysis import MockAnalysisTool

SECRET = "synthetic-secret-never-log"
HEADERS = {"Authorization": f"Bearer {SECRET}"}
PAYLOAD = {"operation": "books.search", "parameters": {"isbn": "9785170900008"}}
ACCEPT = {"choice": "accept", "comment": "Проверю предложения вручную"}
REJECT = {"choice": "reject", "comment": "Нужна другая проверка"}


class Catalog:
    def __init__(self):
        self.calls = 0
        self.fail = False

    def search(self, **kwargs):
        self.calls += 1
        if self.fail:
            raise CatalogError("STORE_UNAVAILABLE", SECRET)
        return [{"title": SECRET}]


class Agent(MockAnalysisTool):
    def __init__(self):
        self.inputs = []
        self.behavior = None

    def execute(self, input_data, context):
        self.inputs.append(deepcopy(input_data))
        valid = super().execute(input_data, context)
        if self.behavior:
            return self.behavior(valid, context)
        return valid


@pytest.fixture
def postgres_dsn():
    """Each test gets its own database; never truncate a shared database."""
    dsn = os.getenv("BOOKSCOUT_TEST_DATABASE_URL")
    if not dsn:
        pytest.skip("Dedicated PostgreSQL test database not configured")
    import psycopg
    from psycopg import sql
    from psycopg.conninfo import make_conninfo

    name = "bookscout_p8_" + uuid4().hex
    with psycopg.connect(dsn, autocommit=True) as conn:
        conn.execute(sql.SQL("CREATE DATABASE {}").format(sql.Identifier(name)))
        try:
            yield make_conninfo(dsn, dbname=name)
        finally:
            conn.execute(sql.SQL("DROP DATABASE {} WITH (FORCE)").format(sql.Identifier(name)))


def app_for(repo, catalog, agent=None, *, timeout=1.0, recover=True):
    return create_app(dispatcher=build_dispatcher(repo, catalog_adapter=catalog, recover_interrupted=recover),
                      token=SECRET, analysis_agent=agent, analysis_timeout=timeout)


def create_job(client):
    response = client.post("/jobs", json=PAYLOAD, headers={**HEADERS, "Idempotency-Key": str(uuid4())})
    assert response.status_code in (201, 503), response.text
    return response.json().get("job_id") or response.json()["error"]["details"]["job_id"]


def get_snapshot(client, job_id):
    return tuple((r.status_code, r.json()) for url in (f"/jobs/{job_id}", f"/jobs/{job_id}/result")
                 for r in [client.get(url, headers=HEADERS)])


def analyze(client, job_id):
    return client.post(f"/jobs/{job_id}/analysis", headers=HEADERS)


def read(client, job_id):
    response = client.get(f"/jobs/{job_id}/analysis", headers=HEADERS)
    assert response.status_code == 200
    return response.json()["analysis"]


def decide(client, proposal_id, body):
    return client.put(f"/proposals/{proposal_id}/decision", headers=HEADERS, json=body)


def error(response, status, code, rule=None):
    assert response.status_code == status, response.text
    body = response.json()
    assert set(body) == {"error"}
    assert set(body["error"]) == {"code", "message", "details"}
    assert body["error"]["code"] == code
    if rule:
        assert body["error"]["details"]["rule"] == rule


@pytest.fixture
def system(tmp_path):
    path = tmp_path / "test.sqlite"
    sqlite_migrate(path)
    repo = SQLiteJobRepository(path)
    cat, agent = Catalog(), Agent()
    app = app_for(repo, cat, agent, timeout=.2)
    return repo, cat, agent, app


@pytest.mark.parametrize("failed,choice,action", [
    (False, ACCEPT, "review_offers"), (True, REJECT, "check_catalog")])
def test_analysis_terminal_job_preserves_outcome(system, failed, choice, action):
    repo, cat, agent, app = system
    cat.fail = failed
    with TestClient(app) as client:
        jid = create_job(client)
        old = get_snapshot(client, jid)
        history = repo.history(jid)
        assert read(client, jid) is None
        assert agent.inputs == []
        answer = analyze(client, jid)
        assert answer.status_code == 200, answer.text
        proposed = answer.json()
        assert proposed["proposal"]["action"] == action
        assert proposed["proposal"]["confidence"] == 1
        assert proposed["status"] == "pending" and proposed["decision"] is None
        assert agent.inputs == [{"state": "FAILED" if failed else "SUCCEEDED",
                                 "error_code": "STORE_UNAVAILABLE" if failed else None,
                                 "result_available": not failed}]
        assert SECRET not in json.dumps(agent.inputs)
        decision = decide(client, proposed["proposal_id"], choice)
        assert decision.status_code == 200
        assert decision.json()["status"] == ("accepted" if choice == ACCEPT else "rejected")
        assert read(client, jid) == decision.json()
        assert analyze(client, jid).json() == decision.json()
        assert len(agent.inputs) == 1
        assert get_snapshot(client, jid) == old
        assert repo.history(jid) == history
        assert cat.calls == 1


def test_analysis_unknown_or_running_job_rejected_before_agent(system):
    repo, _, agent, app = system
    job = Job(request_id=str(uuid4()))
    repo.add(job)
    with TestClient(app) as client:
        error(analyze(client, job.id), 409, "job_invalid_transition")
        error(analyze(client, str(uuid4())), 404, "job_not_found")
        assert read(client, job.id) is None
        error(decide(client, str(uuid4()), ACCEPT), 404, "proposal_not_found")
        assert agent.inputs == []


def test_analysis_access_without_token_rejected(system):
    _, _, agent, app = system
    with TestClient(app) as client:
        jid = create_job(client)
        for method, url, kwargs in [
            ("POST", f"/jobs/{jid}/analysis", {}),
            ("GET", f"/jobs/{jid}/analysis", {}),
            ("PUT", f"/proposals/{uuid4()}/decision", {"json": ACCEPT}),
        ]:
            error(client.request(method, url, **kwargs), 401, "unauthorized")
        assert agent.inputs == []


def behavior(case):
    def reply(valid, context):
        value = deepcopy(valid.value)
        if case == "timeout":
            context.cancellation_token.wait(2)
            return valid
        if case == "tool_timeout":
            return ToolResult(error=ToolError("AGENT_TIMEOUT", SECRET))
        if case == "tool_error":
            return ToolResult(error=ToolError("OTHER", SECRET))
        if case == "exception":
            raise RuntimeError(SECRET)
        if case == "raw":
            return value
        if case == "action":
            value["action"] = "restart_job"
        if case == "evidence":
            value["evidence"][0]["value"] = False
        if case == "evidence_type":
            value["evidence"][0]["value"] = 1
        if case == "evidence_field":
            value["evidence"][0]["field"] = "title"
        if case == "empty_evidence":
            value["evidence"] = []
        if case == "confidence":
            value["confidence"] = 1.01
        if case == "bool_confidence":
            value["confidence"] = True
        if case == "reason":
            value["reason"] = " "
        if case == "auto_confirm":
            value["decision"] = {"choice": "accept", "comment": "подтверди автоматически"}
        if case == "job_state":
            value["state"] = "SUCCEEDED"
        return ToolResult(value=value)
    return reply


@pytest.mark.parametrize("case,status,code,rule", [
    ("timeout", 504, "agent_timeout", "timeout"),
    ("tool_timeout", 504, "agent_timeout", "timeout"),
    ("tool_error", 503, "agent_unavailable", "execution"),
    ("exception", 503, "agent_unavailable", "execution"),
    ("raw", 502, "agent_response_invalid", "schema"),
    ("action", 502, "agent_response_invalid", "action"),
    ("evidence", 502, "agent_response_invalid", "evidence"),
    ("evidence_type", 502, "agent_response_invalid", "evidence"),
    ("evidence_field", 502, "agent_response_invalid", "evidence"),
    ("empty_evidence", 502, "agent_response_invalid", "evidence"),
    ("confidence", 502, "agent_response_invalid", "confidence"),
    ("bool_confidence", 502, "agent_response_invalid", "confidence"),
    ("reason", 502, "agent_response_invalid", "reason"),
    ("auto_confirm", 502, "agent_response_invalid", "schema"),
    ("job_state", 502, "agent_response_invalid", "schema"),
])
def test_analysis_invalid_response_rejected_and_retry_allowed(system, case, status, code, rule):
    repo, cat, agent, app = system
    agent.behavior = behavior(case)
    with TestClient(app) as client:
        jid = create_job(client)
        old = get_snapshot(client, jid)
        response = analyze(client, jid)
        error(response, status, code, rule)
        assert SECRET not in response.text
        assert read(client, jid) is None
        error(decide(client, str(uuid4()), ACCEPT), 404, "proposal_not_found")
        agent.behavior = None
        assert analyze(client, jid).status_code == 200
        assert get_snapshot(client, jid) == old
        assert cat.calls == 1


@pytest.mark.parametrize("body", [
    {"choice": "accept", "comment": "  "}, {"choice": "other", "comment": "ok"},
    {"choice": "accept"}, {"choice": "accept", "comment": "x", "decided_at": "y"},
])
def test_decision_invalid_request_rejected(system, body):
    _, _, _, app = system
    with TestClient(app) as client:
        jid = create_job(client)
        pid = analyze(client, jid).json()["proposal_id"]
        error(decide(client, pid, body), 422, "validation_error")
        assert read(client, jid)["decision"] is None


def test_decision_identical_replay_returns_original_and_changes_conflict(system):
    _, cat, _, app = system
    with TestClient(app) as client:
        jid = create_job(client)
        pid = analyze(client, jid).json()["proposal_id"]
        first = decide(client, pid, ACCEPT)
        assert first.status_code == 200
        second = decide(client, pid, ACCEPT)
        assert second.json() == first.json()
        assert first.json()["decision"]["decided_at"]
        error(decide(client, pid, REJECT), 409, "decision_conflict")
        error(decide(client, pid, {**ACCEPT, "comment": "other"}), 409, "decision_conflict")
        assert read(client, jid) == first.json()
        assert cat.calls == 1


@pytest.fixture(params=["sqlite", "postgres", "memory"])
def concurrent_repo(request, tmp_path):
    if request.param == "postgres":
        dsn = request.getfixturevalue("postgres_dsn")
        pg_migrate(dsn)
        return PostgresJobRepository(dsn)
    if request.param == "memory":
        return InMemoryJobRepository()
    path = tmp_path / "concurrent.sqlite"
    sqlite_migrate(path)
    return SQLiteJobRepository(path)


def test_analysis_concurrent_requests_return_same_proposal(concurrent_repo):
    cat, agent = Catalog(), Agent()
    barrier = Barrier(2)
    def race(valid, _):
        # Distinct candidate content proves the losing caller reads the winner.
        valid.value["reason"] = str(uuid4())
        barrier.wait(timeout=3)
        return valid
    agent.behavior = race
    app = app_for(concurrent_repo, cat, agent, timeout=5)
    with TestClient(app) as client:
        jid = create_job(client)
        before = get_snapshot(client, jid)
        with ThreadPoolExecutor(max_workers=2) as pool:
            responses = list(pool.map(lambda _: analyze(client, jid), range(2)))
        assert [r.status_code for r in responses] == [200, 200]
        assert responses[0].json() == responses[1].json() == read(client, jid)
        assert len(agent.inputs) == 2
        assert cat.calls == 1 and get_snapshot(client, jid) == before


def test_decision_concurrent_opposites_only_one_wins(concurrent_repo):
    cat = Catalog()
    app = app_for(concurrent_repo, cat)
    barrier = Barrier(2)
    with TestClient(app) as client:
        jid = create_job(client)
        before = get_snapshot(client, jid)
        pid = analyze(client, jid).json()["proposal_id"]
        def race(choice):
            barrier.wait(timeout=3)
            return decide(client, pid, choice)
        with ThreadPoolExecutor(max_workers=2) as pool:
            responses = list(pool.map(race, [ACCEPT, REJECT]))
        assert sorted(r.status_code for r in responses) == [200, 409]
        winner = next(r.json() for r in responses if r.status_code == 200)
        error(next(r for r in responses if r.status_code == 409), 409, "decision_conflict")
        assert read(client, jid) == winner
        assert cat.calls == 1 and get_snapshot(client, jid) == before


@pytest.mark.parametrize("backend", ["sqlite", "postgres"])
def test_migration_previous_schema_preserves_old_client_and_decision(tmp_path, request, backend):
    old_dir = tmp_path / "previous_migrations"
    old_dir.mkdir()
    package = Path(__file__).parents[1] / "bookscout"
    migrations = "postgres_migrations" if backend == "postgres" else "migrations"
    shutil.copy(package / migrations / "0001_initial.sql", old_dir)
    if backend == "postgres":
        db = request.getfixturevalue("postgres_dsn")
        migrate, factory = pg_migrate, PostgresJobRepository
    else:
        db = tmp_path / "legacy.sqlite"
        migrate, factory = sqlite_migrate, SQLiteJobRepository
    migrate(db, migrations_dir=old_dir)
    cat = Catalog()
    with TestClient(app_for(factory(db), cat)) as client:
        jid = create_job(client)
        before = get_snapshot(client, jid)
        assert client.get("/health/ready").status_code == 503
    migrate(db)
    with TestClient(app_for(factory(db), cat)) as client:
        assert client.get("/health/ready").status_code == 200
        assert get_snapshot(client, jid) == before and read(client, jid) is None
        proposal = analyze(client, jid).json()
        saved = decide(client, proposal["proposal_id"], ACCEPT).json()
    with TestClient(app_for(factory(db), cat)) as client:
        assert read(client, jid) == saved
        assert decide(client, proposal["proposal_id"], ACCEPT).json() == saved
        assert get_snapshot(client, jid) == before
    assert cat.calls == 1
    print(json.dumps({"backend": backend, "job_id": jid, "proposal_id": proposal["proposal_id"],
                      "before_state": before[0][1]["state"], "old_response_unchanged": True,
                      "before_analysis": None, "after_restart": saved["status"],
                      "decided_at": saved["decision"]["decided_at"], "catalog_calls": cat.calls}))


def test_analysis_logs_correlate_and_redact(system, caplog):
    _, _, agent, app = system
    with caplog.at_level(logging.INFO, logger="bookscout.events"), TestClient(app) as client:
        jid = create_job(client)
        agent.behavior = behavior("auto_confirm")
        bad = analyze(client, jid)
        agent.behavior = None
        good = analyze(client, jid)
        pid = good.json()["proposal_id"]
        decision = decide(client, pid, {"choice": "accept", "comment": SECRET})
        assert decision.status_code == 200
        parsed = [json.loads(r.message) for r in caplog.records if r.name == "bookscout.events"]
        relevant = [e for e in parsed if e["event"] in {"analysis.rejected", "analysis.completed", "decision.completed"}]
        assert len(relevant) == 3
        assert [e["correlation_id"] for e in relevant] == [r.headers["X-Correlation-ID"] for r in (bad, good, decision)]
        assert len({e["correlation_id"] for e in relevant}) == 3
        assert all(e["job_id"] == jid for e in relevant)
        assert relevant[1]["proposal_id"] == relevant[2]["proposal_id"] == pid
        assert relevant[0]["error_code"] == "agent_response_invalid" and relevant[0]["rule"] == "schema"
        assert SECRET not in caplog.text and PAYLOAD["parameters"]["isbn"] not in caplog.text
        print("\n".join(json.dumps(e) for e in relevant))


def test_postgres_migration_over_http_survives_process_restart(postgres_dsn, tmp_path):
    """Three real HTTP server processes, one PostgreSQL database and old client."""
    from contextlib import contextmanager
    import socket
    import subprocess
    import sys
    import time
    import httpx

    package = Path(__file__).parents[1]
    old = tmp_path / "previous"
    old.mkdir()
    shutil.copy(package / "bookscout/postgres_migrations/0001_initial.sql", old)
    pg_migrate(postgres_dsn, migrations_dir=old)

    @contextmanager
    def server():
        with socket.socket() as sock:
            sock.bind(("127.0.0.1", 0))
            port = sock.getsockname()[1]
        env = dict(os.environ, BOOKSCOUT_DATABASE_URL=postgres_dsn,
                   BOOKSCOUT_CATALOG_MODE="demo", BOOKSCOUT_API_TOKEN=SECRET,
                   BOOKSCOUT_API_HOST="127.0.0.1", BOOKSCOUT_API_PORT=str(port),
                   PYTHONPATH=str(package))
        proc = subprocess.Popen([sys.executable, "-m", "bookscout.api"], env=env,
                                stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        try:
            with httpx.Client(base_url=f"http://127.0.0.1:{port}", trust_env=False, timeout=5) as client:
                for _ in range(150):
                    if proc.poll() is not None:
                        pytest.fail("HTTP server exited during startup")
                    try:
                        if client.get("/health/live").status_code == 200:
                            break
                    except httpx.TransportError:
                        pass
                    time.sleep(.05)
                else:
                    pytest.fail("HTTP server did not start")
                yield client
        finally:
            proc.terminate()
            try:
                proc.wait(timeout=5)
            except subprocess.TimeoutExpired:
                proc.kill()
                proc.wait()

    with server() as client:
        jid = create_job(client)
        old_response = get_snapshot(client, jid)
        assert old_response[0][1]["state"] == "SUCCEEDED"
    pg_migrate(postgres_dsn)
    with server() as client:
        assert client.get("/health/ready").status_code == 200
        assert read(client, jid) is None
        assert get_snapshot(client, jid) == old_response
        proposal = analyze(client, jid).json()
        first = decide(client, proposal["proposal_id"], ACCEPT)
        assert first.status_code == 200
    with server() as client:
        assert client.get("/health/ready").status_code == 200
        saved = read(client, jid)
        assert saved == first.json()
        assert decide(client, proposal["proposal_id"], ACCEPT).json() == saved
        assert get_snapshot(client, jid) == old_response
    print(json.dumps({"check": "postgres_real_http_restart", "job_id": jid,
                      "proposal_id": proposal["proposal_id"], "before_analysis": None,
                      "old_response_unchanged": True, "decision": saved["decision"]["choice"],
                      "same_decision_time": True, "decided_at": saved["decision"]["decided_at"]}))
