from threading import Event, Thread
import pytest

from bookscout.app import build_dispatcher
from bookscout.core.contracts import ToolContext
from bookscout.core.dispatcher import Dispatcher
from bookscout.core.errors import ConcurrentToolExecution, InvalidTransition, UnknownOperation, ValidationError
from bookscout.core.job import Job, JobState
from bookscout.core.registry import ToolRegistry
from bookscout.core.repository import InMemoryJobRepository
from bookscout.tools.builtin import ValidateIsbnTool

VALID_ISBN = "9785170900008"


def test_happy_path_from_created_to_succeeded():
    dispatcher = build_dispatcher()
    job = dispatcher.dispatch("books.search", {"isbn": VALID_ISBN})
    assert job.state is JobState.SUCCEEDED
    assert job.result["offers"]
    assert job.result["offers"][0]["currency"] == "RUB"


# Z1 — a Job cannot run two Tools at once.
def test_job_rejects_second_concurrent_tool_execution():
    job = Job(request_id="z1")
    entered, release = Event(), Event()
    errors = []

    def first():
        with job.tool_execution():
            entered.set()
            release.wait(timeout=2)

    def second():
        entered.wait(timeout=2)
        try:
            with job.tool_execution():
                pass
        except Exception as exc:
            errors.append(exc)
        finally:
            release.set()

    a, b = Thread(target=first), Thread(target=second)
    a.start(); b.start(); a.join(timeout=3); b.join(timeout=3)
    assert len(errors) == 1 and isinstance(errors[0], ConcurrentToolExecution)


# Z2 — recovery converts persisted in-flight work into FAILED / APP_RESTARTED.
def test_dispatcher_recovery_marks_interrupted_job_failed():
    repo = InMemoryJobRepository()
    job = Job(request_id="z2")
    repo.add(job)
    job.transition(JobState.VALIDATING)
    Dispatcher(ToolRegistry(), repo, recover_interrupted=True)
    assert job.state is JobState.FAILED
    assert job.error_code == "APP_RESTARTED"


# Z3 — cancellation is terminal; a late success cannot resurrect the Job.
def test_job_rejects_success_transition_after_cancellation():
    job = Job(request_id="z3")
    job.transition(JobState.VALIDATING)
    job.cancel()
    with pytest.raises(InvalidTransition):
        job.transition(JobState.SUCCEEDED)
    assert job.state is JobState.CANCELLED


# Z4 — FAILED cannot later become SUCCEEDED without a new client command.
def test_job_rejects_second_terminal_transition_after_failure():
    job = Job(request_id="z4")
    job.transition(JobState.VALIDATING)
    job.transition(JobState.FAILED, error_code="TEST_FAILURE")
    with pytest.raises(InvalidTransition):
        job.transition(JobState.SUCCEEDED)
    assert job.state is JobState.FAILED


# Z5 — SUCCEEDED is reachable only after NORMALIZING.
def test_job_rejects_success_transition_before_normalization():
    job = Job(request_id="z5")
    with pytest.raises(InvalidTransition):
        job.transition(JobState.SUCCEEDED)
    assert job.state is JobState.CREATED


# Z6 — terminal successful Job cannot be executed again.
def test_job_rejects_restart_after_success():
    job = Job(request_id="z6")
    for state in (JobState.VALIDATING, JobState.RESOLVING_BOOK,
                  JobState.FETCHING_OFFERS, JobState.NORMALIZING,
                  JobState.SUCCEEDED):
        job.transition(state)
    with pytest.raises(InvalidTransition):
        job.transition(JobState.VALIDATING)
    assert job.state is JobState.SUCCEEDED


def test_dispatcher_unknown_operation_raises_unknown_operation():
    with pytest.raises(UnknownOperation) as exc:
        build_dispatcher().dispatch("books.unknown", {"isbn": VALID_ISBN})
    assert exc.value.code == "unknown_operation"


def test_invalid_input_returns_field_and_does_not_create_job():
    dispatcher = build_dispatcher()
    with pytest.raises(ValidationError) as exc:
        dispatcher.dispatch("books.search", {"isbn": 123})
    assert exc.value.field == "isbn"
    assert dispatcher.jobs.list_all() == []


def test_isbn_checksum_is_checked_inside_tool():
    tool = ValidateIsbnTool()
    context = ToolContext("job", "request", None, Event())
    result = tool.execute({"isbn": "9785170900001"}, context)
    assert result.error.code == "ISBN_CHECKSUM_INVALID"
    assert result.error.field == "isbn"


def test_registry_resolves_tool_by_name():
    registry = ToolRegistry()
    tool = ValidateIsbnTool()
    registry.register(tool)
    assert registry.get("validate_isbn") is tool


def test_missing_required_parameter_is_rejected_before_job_creation():
    dispatcher = build_dispatcher()
    with pytest.raises(ValidationError) as exc:
        dispatcher.dispatch("books.search", {})
    assert exc.value.field == "isbn"
    assert dispatcher.jobs.list_all() == []


# Practice 5: table-driven tests for the Job state machine.
from bookscout.core.job import ALLOWED_TRANSITIONS


@pytest.mark.parametrize(
    ("source", "target"),
    [
        (source, target)
        for source, targets in ALLOWED_TRANSITIONS.items()
        for target in sorted(targets, key=lambda state: state.value)
    ],
)
def test_job_transition_allowed_from_current_state_changes_state(source, target):
    job = Job(request_id="transition-positive")
    job.state = source

    job.transition(target)

    assert job.state is target


@pytest.mark.parametrize(
    "source",
    [state for state in JobState if state is not JobState.NORMALIZING],
)
def test_job_transition_to_succeeded_from_wrong_state_raises_invalid_transition(source):
    job = Job(request_id="transition-negative")
    job.state = source

    with pytest.raises(InvalidTransition):
        job.transition(JobState.SUCCEEDED)

    assert job.state is source


@pytest.mark.parametrize(
    ("payload", "expected_field", "expected_rule"),
    [
        ({}, "isbn", "required"),
        ({"isbn": 123}, "isbn", "type"),
        ({"isbn": "978517090000812345"}, "isbn", "maxLength"),
        ({"isbn": VALID_ISBN, "unexpected": True}, "unexpected", "additionalProperties"),
    ],
)
def test_tool_invalid_parameters_rejected_by_registry_before_execution(
    payload, expected_field, expected_rule
):
    registry = ToolRegistry()
    registry.register(ValidateIsbnTool())

    with pytest.raises(ValidationError) as exc:
        registry.validate_input("validate_isbn", payload)

    assert exc.value.field == expected_field
    assert exc.value.details["rule"] == expected_rule


def test_dispatcher_tool_exception_marks_job_failed_without_leaking_exception():
    from bookscout.core.contracts import ToolResult
    from bookscout.core.registry import PipelineStep

    class ExplodingTool:
        name = "exploding"
        version = "1.0"
        input_schema = {
            "type": "object", "required": ["value"],
            "properties": {"value": {"type": "string"}},
            "additionalProperties": False,
        }

        def execute(self, input_data, context):
            raise RuntimeError("private database path /secret/db.sqlite")

    registry = ToolRegistry()
    registry.register(ExplodingTool())
    registry.register_workflow("explode", [
        PipelineStep(
            operation="exploding",
            state=JobState.VALIDATING,
            input_factory=lambda payload: payload,
            success_state=JobState.NORMALIZING,
            failure_state=JobState.FAILED,
        )
    ])
    repository = InMemoryJobRepository()
    dispatcher = Dispatcher(registry, repository, recover_interrupted=False)

    job = dispatcher.dispatch("explode", {"value": "ok"})

    assert job.state is JobState.FAILED
    assert job.error_code == "INTERNAL_ERROR"
    assert "secret" not in (job.error_message or "")
    assert repository.get(job.id).state is JobState.FAILED


def test_in_memory_repository_create_get_list_and_save_are_consistent():
    repository = InMemoryJobRepository()
    job = Job(request_id="repository-test")

    repository.add(job)
    assert repository.get(job.id) is job
    assert repository.list_all() == [job]

    job.transition(JobState.CANCELLED)
    repository.save(job)
    assert repository.get(job.id).state is JobState.CANCELLED


def test_in_memory_repository_idempotency_returns_existing_job_or_conflict():
    from bookscout.core.errors import IdempotencyConflict

    repository = InMemoryJobRepository()
    first, created = repository.create_or_get(Job(request_id="first"), "key-12345678", "hash-a")
    repeated, created_again = repository.create_or_get(
        Job(request_id="second"), "key-12345678", "hash-a"
    )

    assert created is True
    assert created_again is False
    assert repeated is first
    with pytest.raises(IdempotencyConflict):
        repository.get_by_idempotency_key("key-12345678", "hash-b")


def test_registry_rejects_duplicate_tool_and_empty_workflow():
    registry = ToolRegistry()
    tool = ValidateIsbnTool()
    registry.register(tool)

    with pytest.raises(ValueError):
        registry.register(tool)
    with pytest.raises(ValueError):
        registry.register_workflow("empty", [])


@pytest.mark.parametrize(
    ("failure", "expected_status", "expected_code"),
    [
        (TimeoutError("timeout"), "timeout", "STORE_TIMEOUT"),
        (RuntimeError("private adapter error"), "error", "STORE_UNAVAILABLE"),
    ],
)
def test_store_tool_external_adapter_failure_is_reported_without_exception_leak(
    failure, expected_status, expected_code
):
    from bookscout.tools.builtin import SearchStoreOffersTool

    class FailingAdapter:
        source_id = "failing-store"

        def search(self, edition, context):
            raise failure

    tool = SearchStoreOffersTool([FailingAdapter()])
    context = ToolContext("job", "request", None, Event())
    edition = {"edition_id": "edition-1", "isbn13": VALID_ISBN}

    result = tool.execute({"edition": edition}, context)

    assert result.error is None
    assert result.value["offers"] == []
    assert result.value["source_results"][0]["status"] == expected_status
    assert result.value["source_results"][0]["error_code"] == expected_code
    assert "private" not in str(result.value)


@pytest.mark.parametrize("price", [-1, 100_000_000_001])
def test_store_tool_rejects_offer_prices_outside_supported_range(price):
    from bookscout.tools.builtin import SearchStoreOffersTool

    class PriceAdapter:
        source_id = "price-store"

        def search(self, edition, context):
            return [{
                "source_id": self.source_id, "title": "Book", "isbn13": VALID_ISBN,
                "price_minor": price, "currency": "RUB", "delivery_minor": None,
                "availability": "in_stock", "product_url": "https://store.example/book",
            }]

    result = SearchStoreOffersTool([PriceAdapter()]).execute(
        {"edition": {"edition_id": "edition-1", "isbn13": VALID_ISBN}},
        ToolContext("job", "request", None, Event()),
    )

    assert result.value["offers"] == []
    assert result.value["source_results"][0]["error_code"] == "STORE_RESPONSE_INVALID"


@pytest.fixture(autouse=True)
def offline_catalog(monkeypatch):
    monkeypatch.setenv("BOOKSCOUT_CATALOG_MODE", "demo")
