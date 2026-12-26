"""Read-only operator advice, separate from the Job workflow."""
from concurrent.futures import ThreadPoolExecutor, TimeoutError as FutureTimeout
from copy import deepcopy
from datetime import datetime, timedelta, timezone
from math import isfinite
from threading import BoundedSemaphore, Event, Lock
from typing import Protocol
from uuid import uuid4

from .contracts import Tool, ToolContext, ToolError, ToolResult
from .errors import BookScoutError, JobNotFound, InvalidTransition, ValidationError
from .job import TERMINAL_STATES, Job
from .repository import JobRepository


ACTIONS = frozenset({"review_offers", "check_catalog", "verify_isbn", "manual_review"})
SAFE_ERRORS = frozenset({
    "BOOK_NOT_FOUND", "STORE_TIMEOUT", "STORE_UNAVAILABLE", "STORE_RESPONSE_INVALID",
    "STORE_SOURCES_FAILED", "ISBN_FORMAT_INVALID", "ISBN_CHECKSUM_INVALID",
    "BOOK_QUERY_INVALID", "APP_RESTARTED", "INTERNAL_ERROR",
})


class AnalysisError(BookScoutError):
    def __init__(self, code, message, status, *, rule=None):
        super().__init__(message, details={"rule": rule} if rule else {})
        self.code = code
        self.status = status


def proposal_missing():
    return AnalysisError("proposal_not_found", "Предложение не найдено", 404)


def decision_conflict():
    return AnalysisError("decision_conflict", "Решение уже зафиксировано", 409)


def utc_stamp():
    return datetime.now(timezone.utc).isoformat()


def allowed_context(job: Job) -> dict:
    # Never include the raw result, error message, input, auth or request headers.
    return {
        "state": job.state.value,
        "error_code": job.error_code if job.error_code in SAFE_ERRORS else None,
        "result_available": job.result is not None,
    }


def invalid(rule):
    return AnalysisError("agent_response_invalid", "Ответ агента нарушает контракт", 502, rule=rule)


def validate_proposal(value, context):
    if not isinstance(value, dict) or set(value) != {"action", "reason", "evidence", "confidence"}:
        raise invalid("schema")
    action, reason, evidence, confidence = (value[k] for k in ("action", "reason", "evidence", "confidence"))
    if not isinstance(action, str) or action not in ACTIONS:
        raise invalid("action")
    if not isinstance(reason, str) or not reason.strip() or len(reason) > 1000:
        raise invalid("reason")
    if type(confidence) not in (int, float) or not 0 <= confidence <= 1 or not isfinite(confidence):
        raise invalid("confidence")
    if not isinstance(evidence, list) or not 1 <= len(evidence) <= len(context):
        raise invalid("evidence")
    seen = set()
    for fact in evidence:
        if not isinstance(fact, dict) or set(fact) != {"field", "value"}:
            raise invalid("evidence")
        field, actual = fact["field"], fact["value"]
        if not isinstance(field, str) or field not in context or field in seen:
            raise invalid("evidence")
        expected = context[field]
        if type(actual) is not type(expected) or actual != expected:
            raise invalid("evidence")
        seen.add(field)
    return deepcopy(value)


class ProposalRepository(Protocol):
    def get_for_job(self, job_id: str) -> dict | None: ...
    def create_or_get(self, proposal: dict) -> dict: ...
    def decide(self, proposal_id: str, choice: str, comment: str) -> dict: ...


class InMemoryProposalRepository:
    """Test adapter; all mutations protected by one lock."""
    def __init__(self):
        self._rows = {}
        self._lock = Lock()

    def get_for_job(self, job_id):
        with self._lock:
            return deepcopy(self._rows.get(job_id))

    def create_or_get(self, proposal):
        with self._lock:
            return deepcopy(self._rows.setdefault(proposal["job_id"], deepcopy(proposal)))

    def decide(self, proposal_id, choice, comment):
        with self._lock:
            for row in self._rows.values():
                if row["proposal_id"] == proposal_id:
                    if row["decision"] is None:
                        row["decision"] = {"choice": choice, "comment": comment, "decided_at": utc_stamp()}
                        row["status"] = "accepted" if choice == "accept" else "rejected"
                    elif (row["decision"]["choice"], row["decision"]["comment"]) != (choice, comment):
                        raise decision_conflict()
                    return deepcopy(row)
        raise proposal_missing()


# Limit the total number of outstanding synchronous Tools. A late Tool has no
# repository reference and cannot persist anything. Future.cancel() cannot
# stop an already running thread; the slot remains held until it exits.
_POOL = ThreadPoolExecutor(max_workers=4, thread_name_prefix="bookscout-advice")
_SLOTS = BoundedSemaphore(4)


class AnalysisService:
    def __init__(self, jobs: JobRepository, proposals: ProposalRepository, agent: Tool, *, timeout=1.0):
        if not 0 < timeout <= 10:
            raise ValueError("Invalid analysis timeout")
        self.jobs, self.proposals, self.agent, self.timeout = jobs, proposals, agent, timeout

    def _job(self, job_id):
        job = self.jobs.get(job_id)
        if job is None:
            raise JobNotFound("Job не найдена", field="job_id")
        return job

    def read(self, job_id):
        self._job(job_id)
        return self.proposals.get_for_job(job_id)

    def analyze(self, job_id, correlation_id):
        job = self._job(job_id)
        if job.state not in TERMINAL_STATES:
            raise InvalidTransition("Анализ доступен только для завершённой Job")
        previous = self.proposals.get_for_job(job_id)
        if previous is not None:
            return previous
        context = allowed_context(job)
        result = self._call_agent(job_id, correlation_id, context)
        if not isinstance(result, ToolResult):
            raise invalid("schema")
        if result.error is not None:
            if not isinstance(result.error, ToolError):
                raise invalid("schema")
            if result.error.code == "AGENT_TIMEOUT":
                raise AnalysisError("agent_timeout", "Истекло время анализа", 504, rule="timeout")
            raise AnalysisError("agent_unavailable", "Агент недоступен", 503, rule="execution")
        value = validate_proposal(result.value, context)
        return self.proposals.create_or_get({
            "proposal_id": str(uuid4()), "job_id": job_id, "status": "pending",
            "proposal": value, "created_at": utc_stamp(), "decision": None,
        })

    def _call_agent(self, job_id, correlation_id, context):
        if not _SLOTS.acquire(blocking=False):
            raise AnalysisError("agent_unavailable", "Агент занят", 503, rule="busy")
        cancel = Event()
        tool_context = ToolContext(job_id, correlation_id,
                                   datetime.now(timezone.utc) + timedelta(seconds=self.timeout), cancel)
        try:
            future = _POOL.submit(self.agent.execute, deepcopy(context), tool_context)
        except Exception:
            _SLOTS.release()
            raise AnalysisError("agent_unavailable", "Агент недоступен", 503, rule="execution") from None
        future.add_done_callback(lambda _: _SLOTS.release())
        try:
            return future.result(timeout=self.timeout)
        except FutureTimeout:
            cancel.set()
            future.cancel()
            raise AnalysisError("agent_timeout", "Истекло время анализа", 504, rule="timeout") from None
        except Exception:
            raise AnalysisError("agent_unavailable", "Агент недоступен", 503, rule="execution") from None

    def decide(self, proposal_id, choice, comment):
        if choice not in ("accept", "reject"):
            raise ValidationError("Недопустимый выбор", field="choice")
        if not isinstance(comment, str) or not comment.strip() or len(comment) > 1000:
            raise ValidationError("Нужен непустой комментарий до 1000 символов", field="comment")
        return self.proposals.decide(proposal_id, choice, comment)
