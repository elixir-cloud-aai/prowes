"""Tests of queuing the tracking of runs, also again after it was lost."""

from collections.abc import Iterator
from datetime import UTC, datetime, timedelta
import logging
from typing import Any

from bson import encode
from celery.exceptions import SoftTimeLimitExceeded
from celery.signals import worker_ready, worker_shutting_down
from connexion import App
from foca import get_collection
from foca.testing import Client
from kombu.exceptions import OperationalError
from pymongo.collection import Collection
from pymongo.errors import AutoReconnect, DocumentTooLarge, OperationFailure
import pytest

from pro_wes.celery_worker import celery
from pro_wes.config_models import CustomConfig
from pro_wes.exceptions import EngineRequestNotSent
from pro_wes.ga4gh.wes.client_wes import WesClient
from pro_wes.ga4gh.wes.models import RunId, RunStatus, State
from pro_wes.tasks import queue_tracking, track_run_progress
from pro_wes.tasks.queue_tracking import task__resume_tracking
from pro_wes.tasks.track_run_progress import task__track_run_progress
from pro_wes.utils import tracking
from pro_wes.utils.db import DbDocumentConnector
from pro_wes.utils.db_names import RUN_COLLECTION, RUN_DB
from tests.conftest import BACKEND_URL

BASE_PATH = "/ga4gh/wes/v1"
TASK_ID = "task-1"
REMOTE_RUN_ID = "REMOTE1"
RUN_REQUEST = {
    "workflow_params": "{}",
    "workflow_type": "CWL",
    "workflow_type_version": "v1.0",
    "workflow_url": "https://example.org/workflow.cwl",
}


# as MongoDB returns times: in UTC, without time zone
LONG_AGO = datetime(2020, 1, 1)


class WorkerKilled(BaseException):
    """The worker is killed: nothing in the task handles this."""


class FakeWes:
    """Fake remote WES.

    Attributes:
        states: States that it reports, in order; `None` kills the worker.
        logs: Run logs that it sends, in order; `None` kills the worker. The
            last one is sent again and again.
        requests: Names of the requests, in order.
    """

    def __init__(self) -> None:
        """Class constructor."""
        self.states: list[State | None] = []
        self.logs: list[dict[str, Any] | None] = [{}]
        self.requests: list[str] = []

    def get_run(self, **_kwargs: Any) -> dict[str, Any]:
        """Send the next run log.

        Args:
            **_kwargs: Arguments; ignored.

        Returns:
            The run log.

        Raises:
            WorkerKilled: The worker is killed.
        """
        self.requests.append("log")
        log = self.logs.pop(0) if len(self.logs) > 1 else self.logs[0]
        if log is None:
            raise WorkerKilled
        return dict(log)

    def get_run_status(self, **_kwargs: Any) -> RunStatus:
        """Send the next state.

        Args:
            **_kwargs: Arguments; ignored.

        Returns:
            The run status.

        Raises:
            WorkerKilled: The worker is killed.
        """
        self.requests.append("status")
        state = self.states.pop(0)
        if state is None:
            raise WorkerKilled
        return RunStatus(run_id=REMOTE_RUN_ID, state=state)


@pytest.fixture
def wes(monkeypatch: pytest.MonkeyPatch) -> FakeWes:
    """Replace the remote WES.

    Args:
        monkeypatch: Monkeypatch fixture of the test.

    Returns:
        The fake WES.
    """
    fake = FakeWes()
    monkeypatch.setattr(WesClient, "get_run", lambda _self, **kw: fake.get_run(**kw))
    monkeypatch.setattr(
        WesClient, "get_run_status", lambda _self, **kw: fake.get_run_status(**kw)
    )
    monkeypatch.setattr(
        WesClient, "post_run", lambda _self, **_kw: RunId(run_id=REMOTE_RUN_ID)
    )
    return fake


class FakeBroker:
    """Fake message broker.

    Attributes:
        queue: Keyword arguments and options of the queued tasks, in order.
        available: Whether tasks can be queued.
    """

    def __init__(self) -> None:
        """Class constructor."""
        self.queue: list[tuple[dict[str, Any], dict[str, Any]]] = []
        self.available = True

    def apply_async(self, _args: Any, kwargs: dict[str, Any], **options: Any) -> None:
        """Queue a task.

        Args:
            _args: Positional arguments of the task; ignored.
            kwargs: Keyword arguments of the task.
            **options: Options of the task.

        Raises:
            OperationalError: The broker is unavailable.
        """
        if not self.available:
            raise OperationalError("connection refused")
        self.queue.append((kwargs, options))

    def run_next(self) -> None:
        """Run the next queued task, as a worker would."""
        kwargs, options = self.queue.pop(0)
        task__track_run_progress.push_request(id=options["task_id"])
        try:
            task__track_run_progress.run(**kwargs)
        finally:
            task__track_run_progress.pop_request()


@pytest.fixture
def broker(monkeypatch: pytest.MonkeyPatch) -> FakeBroker:
    """Replace the message broker.

    Args:
        monkeypatch: Monkeypatch fixture of the test.

    Returns:
        The fake broker.
    """
    fake = FakeBroker()
    monkeypatch.setattr(task__track_run_progress, "apply_async", fake.apply_async)
    return fake


@pytest.fixture
def runs(foca_app: App) -> Iterator[Collection[dict[str, Any]]]:
    """Get the collection of the runs, within the app context.

    Args:
        foca_app: The app.

    Yields:
        The collection.
    """
    with foca_app.app.app_context():
        yield get_collection(RUN_DB, RUN_COLLECTION)


def _store_run(
    runs: Collection[dict[str, Any]], state: str = "UNKNOWN", **fields: Any
) -> None:
    """Store a run that was sent to the remote WES, its tracking being due.

    Args:
        runs: Collection of the runs.
        state: State of the run.
        **fields: Further fields of the document.
    """
    task_id = fields.get("task_id", TASK_ID)
    runs.insert_one(
        {
            "task_id": task_id,
            "run_log": {"run_id": f"RUN-{task_id}", "state": state},
            "wes_endpoint": {
                "host": BACKEND_URL,
                "base_path": BASE_PATH,
                "run_id": REMOTE_RUN_ID,
            },
            "tracking": {"holder": None, "due": _ago()},
            **fields,
        }
    )


def _ago() -> datetime:
    """Get a time that has passed.

    Returns:
        The time, in UTC.
    """
    return datetime.now(UTC) - timedelta(seconds=1)


def _run(runs: Collection[dict[str, Any]]) -> dict[str, Any]:
    """Get the only run.

    Args:
        runs: Collection of the runs.

    Returns:
        Run document.
    """
    document = runs.find_one({})
    assert document is not None
    return document


def _pass_time(runs: Collection[dict[str, Any]]) -> None:
    """Have the holds of all runs expire.

    Args:
        runs: Collection of the runs.
    """
    runs.update_many(
        {"tracking.due": {"$ne": None}}, {"$set": {"tracking.due": _ago()}}
    )


def test_worker_killed(
    foca_client: Client,
    runs: Collection[dict[str, Any]],
    wes: FakeWes,
    broker: FakeBroker,
) -> None:
    """A new worker goes on tracking a run whose worker was killed."""
    response = foca_client.post(f"{BASE_PATH}/runs", data=RUN_REQUEST)
    assert response.status_code == 200
    wes.states = [State.RUNNING, None]
    with pytest.raises(WorkerKilled):
        broker.run_next()
    assert _run(runs)["run_log"]["state"] == "RUNNING"

    # not as long as the killed task holds the run
    assert task__resume_tracking.run(unmarked=True) == 0

    _pass_time(runs)
    assert task__resume_tracking.run() == 1
    # by one worker only
    assert task__resume_tracking.run() == 0
    assert len(broker.queue) == 1
    # the state isn't reset
    wes.logs = [{"outputs": {}}, {"outputs": {"out": 1}}]
    wes.states = [State.COMPLETE]
    states: list[str] = []
    store = DbDocumentConnector.update_run_state

    def _record(self: DbDocumentConnector, state: str) -> None:
        """Record a state, and store it.

        Args:
            self: Connector to the run document.
            state: The state.
        """
        states.append(state)
        store(self, state)

    with pytest.MonkeyPatch.context() as patch:
        patch.setattr(DbDocumentConnector, "update_run_state", _record)
        broker.run_next()
    assert states == ["COMPLETE"]
    run = _run(runs)
    assert run["run_log"]["state"] == "COMPLETE"
    assert run["run_log"]["outputs"] == {"out": 1}
    # tracking has ended
    assert run["tracking"] == {"holder": None, "due": None}
    assert task__resume_tracking.run(unmarked=True) == 0


def test_worker_killed_before_final_log(
    runs: Collection[dict[str, Any]], wes: FakeWes, broker: FakeBroker
) -> None:
    """Outputs are stored if the worker is killed after storing the state."""
    _store_run(runs)
    task__resume_tracking.run()
    wes.states = [State.COMPLETE]
    wes.logs = [{}, None]
    with pytest.raises(WorkerKilled):
        broker.run_next()
    assert _run(runs)["run_log"]["state"] == "COMPLETE"
    _pass_time(runs)
    assert task__resume_tracking.run() == 1
    wes.logs = [{"outputs": {"out": 1}}]
    wes.requests.clear()
    broker.run_next()
    # the final state is kept, and not requested again
    assert wes.requests == ["log"]
    assert _run(runs)["run_log"]["state"] == "COMPLETE"
    assert _run(runs)["run_log"]["outputs"] == {"out": 1}
    assert _run(runs)["tracking"]["due"] is None


def test_run_not_tracked_twice(
    runs: Collection[dict[str, Any]], wes: FakeWes, broker: FakeBroker
) -> None:
    """Tasks do nothing for runs that another task tracks, or that ended."""
    _store_run(runs)
    task__resume_tracking.run()
    broker.queue *= 3

    def _track_twice(**_kwargs: Any) -> RunStatus:
        """Run another task for the run while this one polls it.

        Args:
            **_kwargs: Arguments; ignored.

        Returns:
            The final run status.
        """
        wes.requests.clear()
        broker.run_next()
        assert wes.requests == []
        return RunStatus(run_id=REMOTE_RUN_ID, state=State.COMPLETE)

    wes.get_run_status = _track_twice  # type: ignore[method-assign]
    broker.run_next()
    assert _run(runs)["run_log"]["state"] == "COMPLETE"
    # tracking has ended
    wes.requests.clear()
    broker.run_next()
    assert wes.requests == []


@pytest.mark.parametrize("extended", [True, False])
def test_hold_expired(
    runs: Collection[dict[str, Any]],
    wes: FakeWes,
    broker: FakeBroker,
    monkeypatch: pytest.MonkeyPatch,
    extended: bool,
) -> None:
    """Tasks extend their hold, and stop once they have lost it."""
    _store_run(runs)
    task__resume_tracking.run()
    # each time the hold is extended counts as late
    monkeypatch.setattr(track_run_progress, "_hold_seconds", lambda _config: 0)
    holds: list[dict[str, Any]] = []

    def _get_run_status(**_kwargs: Any) -> RunStatus:
        """Record the hold; have it taken over unless it is to be extended.

        Args:
            **_kwargs: Arguments; ignored.

        Returns:
            The run status, final once the hold was extended.
        """
        holds.append(_run(runs)["tracking"])
        # long ago, so that any extension is later
        runs.update_one({}, {"$set": {"tracking.due": LONG_AGO}})
        if not extended:
            assert task__resume_tracking.run() == 1
        state = State.COMPLETE if len(holds) == 3 else State.RUNNING
        return RunStatus(run_id=REMOTE_RUN_ID, state=state)

    wes.get_run_status = _get_run_status  # type: ignore[method-assign]
    broker.run_next()
    if extended:
        assert len({hold["holder"] for hold in holds}) == 1
        # the time that had passed is extended before each request
        assert len(holds) == 3
        assert all(hold["due"] > LONG_AGO for hold in holds)
        assert _run(runs)["run_log"]["state"] == "COMPLETE"
        assert _run(runs)["tracking"]["due"] is None
    else:
        assert len(holds) == 1
        # `RUNNING` isn't stored without a hold
        assert _run(runs)["run_log"]["state"] == "INITIALIZING"
        # left to the task that was queued
        assert _run(runs)["tracking"]["due"] is not None
        assert len(broker.queue) == 1


@pytest.mark.parametrize(("due", "taken"), [(-1, True), (60, False)])
def test_take_held_run(
    runs: Collection[dict[str, Any]], due: float, taken: bool
) -> None:
    """Tasks take runs that another one holds only once the hold has expired."""
    _store_run(runs, tracking={"holder": "other", "due": tracking.due_in(due)})
    hold = tracking.TrackingHold(collection=runs, task_id=TASK_ID, seconds=60)
    assert hold.take() is taken
    holder = _run(runs)["tracking"]["holder"]
    assert holder == (hold.holder if taken else "other")


def test_end_hold_of_other_task(runs: Collection[dict[str, Any]]) -> None:
    """Tasks that lost their hold don't end the tracking of the new holder."""
    _store_run(runs)
    hold = tracking.TrackingHold(collection=runs, task_id=TASK_ID, seconds=60)
    assert hold.take()
    _pass_time(runs)
    other = tracking.TrackingHold(collection=runs, task_id=TASK_ID, seconds=60)
    assert other.take()
    before = _run(runs)["tracking"]
    hold.end()
    assert _run(runs)["tracking"] == before


def test_broker_unavailable_for_held_run(
    runs: Collection[dict[str, Any]], broker: FakeBroker
) -> None:
    """Runs that a task holds aren't due if they can't be queued."""
    _store_run(runs, tracking={"holder": "other", "due": tracking.due_in(60)})
    before = _run(runs)
    broker.available = False
    assert not queue_tracking.queue_tracking(runs, before)
    assert _run(runs) == before


@pytest.mark.parametrize("failing", [True, False])
def test_states_of_task_without_hold(
    runs: Collection[dict[str, Any]],
    wes: FakeWes,
    broker: FakeBroker,
    failing: bool,
) -> None:
    """Tasks that lost their hold store no states, and don't end tracking.

    E.g., if the host of the worker was suspended during a request.
    """
    _store_run(runs, "RUNNING")
    task__resume_tracking.run()
    other = tracking.TrackingHold(collection=runs, task_id=TASK_ID, seconds=60)

    def _get_run_status(**_kwargs: Any) -> RunStatus:
        """Have another task take the run, then answer, or fail.

        Args:
            **_kwargs: Arguments; ignored.

        Returns:
            A final run status.

        Raises:
            SoftTimeLimitExceeded: If the request is to fail.
        """
        _pass_time(runs)
        assert other.take()
        if failing:
            raise SoftTimeLimitExceeded
        return RunStatus(run_id=REMOTE_RUN_ID, state=State.CANCELED)

    wes.get_run_status = _get_run_status  # type: ignore[method-assign]
    if failing:
        with pytest.raises(SoftTimeLimitExceeded):
            broker.run_next()
    else:
        broker.run_next()
    run = _run(runs)
    assert run["run_log"]["state"] == "RUNNING"
    assert run["tracking"]["holder"] == other.holder
    assert run["tracking"]["due"] is not None


@pytest.mark.usefixtures("wes")
def test_final_state_kept_without_backend(
    runs: Collection[dict[str, Any]], broker: FakeBroker
) -> None:
    """Runs keep their final state if their WES instance is no longer listed.

    I.e., if the worker was killed before it stored the final run log.
    """
    _store_run(runs, "COMPLETE")
    runs.update_one({}, {"$set": {"wes_endpoint.host": "https://removed.example.org"}})
    assert task__resume_tracking.run() == 1
    with pytest.raises(EngineRequestNotSent):
        broker.run_next()
    assert _run(runs)["run_log"]["state"] == "COMPLETE"
    assert "system_error_by_prowes" not in _run(runs)
    assert _run(runs)["tracking"] == {"holder": None, "due": None}


def test_hold_longer_than_requests() -> None:
    """Holds outlast a wait and a request with all its tries."""
    config = CustomConfig()
    assert track_run_progress._hold_seconds(config) > 2 * (3 + 3 * 30)
    config.post_runs.polling_wait = 600
    assert track_run_progress._hold_seconds(config) > 1200


def test_broker_unavailable(
    foca_client: Client,
    runs: Collection[dict[str, Any]],
    wes: FakeWes,
    broker: FakeBroker,
) -> None:
    """Runs are accepted if they can't be queued, and tracked later."""
    broker.available = False
    response = foca_client.post(f"{BASE_PATH}/runs", data=RUN_REQUEST)
    assert response.status_code == 200
    run_id = response.json()["run_id"]
    assert _run(runs)["run_log"]["state"] == "UNKNOWN"
    # still unavailable
    assert task__resume_tracking.run() == 0
    broker.available = True
    assert task__resume_tracking.run() == 1
    wes.states = [State.COMPLETE]
    broker.run_next()
    status = foca_client.get(f"{BASE_PATH}/runs/{run_id}/status").json()
    assert status["state"] == "COMPLETE"


def test_app_ended_before_queuing(
    runs: Collection[dict[str, Any]], broker: FakeBroker
) -> None:
    """Runs are marked with their remote identifier, before they are queued."""
    _store_run(runs, tracking=None)
    connector = DbDocumentConnector(collection=runs, task_id=TASK_ID)
    document = connector.set_remote_run("REMOTE2")
    assert document.wes_endpoint is not None
    assert document.wes_endpoint.run_id == "REMOTE2"
    assert document.tracking is not None
    assert document.tracking.due is not None
    # left to the app for a while
    assert task__resume_tracking.run(unmarked=True) == 0
    _pass_time(runs)
    assert task__resume_tracking.run() == 1
    assert broker.queue[0][0]["remote_run_id"] == "REMOTE2"


@pytest.mark.parametrize(
    ("state", "fields", "count"),
    [
        ("RUNNING", {}, 1),
        ("UNKNOWN", {"tracking": None}, 1),
        ("COMPLETE", {}, 0),
        ("SYSTEM_ERROR", {}, 0),
        # never forwarded
        ("UNKNOWN", {"wes_endpoint": None}, 0),
        (
            "UNKNOWN",
            {"wes_endpoint": {"host": "h", "base_path": "", "run_id": None}},
            0,
        ),
    ],
)
def test_runs_of_earlier_versions(
    runs: Collection[dict[str, Any]],
    broker: FakeBroker,
    state: str,
    fields: dict[str, Any],
    count: int,
) -> None:
    """Runs without mark are queued if they have a remote run and go on."""
    _store_run(runs, state)
    runs.update_one({}, {"$unset": {"tracking": ""}})
    if fields:
        runs.update_one({}, {"$set": fields})
    assert task__resume_tracking.run() == 0
    assert task__resume_tracking.run(unmarked=True) == count
    assert len(broker.queue) == count


def test_runs_of_earlier_versions_broker_unavailable(
    runs: Collection[dict[str, Any]], broker: FakeBroker
) -> None:
    """All runs of earlier versions are queued once the broker is back."""
    for number in range(3):
        _store_run(runs, "RUNNING", tracking=None, task_id=f"task-{number}")
    broker.available = False
    assert task__resume_tracking.run(unmarked=True) == 0
    broker.available = True
    # the worker looks for runs without mark only once
    assert task__resume_tracking.run() == 3
    assert {options["task_id"] for _, options in broker.queue} == {
        "task-0",
        "task-1",
        "task-2",
    }


def test_time_limit(
    runs: Collection[dict[str, Any]],
    broker: FakeBroker,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Tasks that are queued again have the configured time limit."""
    config = CustomConfig()
    config.post_runs.timeout_job = 60
    monkeypatch.setattr(queue_tracking, "get_custom_config", lambda _model: config)
    _store_run(runs)
    task__resume_tracking.run()
    assert broker.queue[0][1] == {"task_id": TASK_ID, "soft_time_limit": 60}


def test_database_error_while_tracking(
    runs: Collection[dict[str, Any]],
    wes: FakeWes,
    broker: FakeBroker,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Tracking is queued again after database errors."""
    _store_run(runs)
    task__resume_tracking.run()
    wes.states = [State.RUNNING]

    def _fail(*_args: Any, **_kwargs: Any) -> None:
        """Fail to store a state.

        Args:
            *_args: Positional arguments; ignored.
            **_kwargs: Keyword arguments; ignored.

        Raises:
            AutoReconnect: Always.
        """
        raise AutoReconnect("down")

    with monkeypatch.context() as patch:
        patch.setattr(DbDocumentConnector, "update_run_state", _fail)
        with pytest.raises(AutoReconnect):
            broker.run_next()
    _pass_time(runs)
    assert task__resume_tracking.run() == 1
    wes.states = [State.COMPLETE]
    broker.run_next()
    assert _run(runs)["run_log"]["state"] == "COMPLETE"


@pytest.mark.usefixtures("wes")
def test_invalid_document(runs: Collection[dict[str, Any]], broker: FakeBroker) -> None:
    """Runs whose document is invalid fail, and aren't tracked again."""
    _store_run(runs, attachments="invalid")
    task__resume_tracking.run()
    with pytest.raises(ValueError, match="does not conform"):
        broker.run_next()
    run = _run(runs)
    assert run["run_log"]["state"] == "SYSTEM_ERROR"
    assert run["system_error_by_prowes"] is True
    assert run["tracking"] == {"holder": None, "due": None}


def test_run_log_not_storable(
    runs: Collection[dict[str, Any]],
    wes: FakeWes,
    broker: FakeBroker,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """Fields that MongoDB can't store are left out; the run is tracked on.

    The in-memory database has no limits, so updates are encoded, and
    limited, as by the MongoDB client.
    """
    _store_run(runs)
    task__resume_tracking.run()
    update = type(runs).find_one_and_update

    def _limited(self: Any, query: Any, change: Any, **kwargs: Any) -> Any:
        """Update a document unless MongoDB can't store the change.

        Args:
            self: The collection.
            query: Filter of the update.
            change: The update.
            **kwargs: Further arguments.

        Returns:
            Result of the update.

        Raises:
            DocumentTooLarge: The update is too large.
        """
        if len(encode(change)) > 1000:
            raise DocumentTooLarge("s3cret")
        return update(self, query, change, **kwargs)

    monkeypatch.setattr(type(runs), "find_one_and_update", _limited)
    wes.states = [State.COMPLETE]
    wes.logs = [
        {
            "outputs": {"number": 2**64},
            "run_log": {"exit_code": 0},
            "task_logs": [{"name": "s3cret" * 200}],
        }
    ]
    with caplog.at_level(logging.WARNING):
        broker.run_next()
    run_log = _run(runs)["run_log"]
    assert run_log["state"] == "COMPLETE"
    assert run_log["run_log"]["exit_code"] == 0
    assert "outputs" not in run_log
    assert "task_logs" not in run_log
    assert (
        "Field 'outputs' of the run log can't be stored: OverflowError" in caplog.text
    )
    assert "'task_logs' of the run log can't be stored: DocumentTooLarge" in caplog.text
    assert "s3cret" not in caplog.text


def test_run_log_of_task_without_hold(
    runs: Collection[dict[str, Any]], wes: FakeWes, broker: FakeBroker
) -> None:
    """Tasks that lost their hold don't overwrite the run log."""
    _store_run(runs, "RUNNING")
    task__resume_tracking.run()
    other = tracking.TrackingHold(collection=runs, task_id=TASK_ID, seconds=60)

    def _get_run(**_kwargs: Any) -> dict[str, Any]:
        """Have another task take the run and store a newer run log.

        Args:
            **_kwargs: Arguments; ignored.

        Returns:
            An older run log.
        """
        _pass_time(runs)
        assert other.take()
        runs.update_one({}, {"$set": {"run_log.outputs": {"out": "new"}}})
        return {"outputs": {"out": "old"}}

    wes.get_run = _get_run  # type: ignore[method-assign]
    broker.run_next()
    # stopped before it requested a status
    assert wes.requests == []
    assert _run(runs)["run_log"]["outputs"] == {"out": "new"}
    assert _run(runs)["tracking"]["holder"] == other.holder


@pytest.mark.parametrize(
    ("codes", "storable"),
    [
        ([10334], False),
        ([15], False),
        ([52], False),
        ([13], True),
        ([None], True),
        # all fields at once, then the first one
        ([10334, 13], True),
    ],
)
def test_run_log_refused_by_server(
    runs: Collection[dict[str, Any]],
    wes: FakeWes,
    broker: FakeBroker,
    monkeypatch: pytest.MonkeyPatch,
    codes: list[int | None],
    storable: bool,
) -> None:
    """Fields are left out only if the server refuses their values.

    After other errors (e.g., missing rights), tracking is queued again.
    """
    _store_run(runs, "RUNNING")
    task__resume_tracking.run()
    wes.states = [State.COMPLETE]
    wes.logs = [{"outputs": {"out": 1}}]

    def _refuse(*_args: Any, **_kwargs: Any) -> None:
        """Refuse an update.

        Args:
            *_args: Positional arguments; ignored.
            **_kwargs: Keyword arguments; ignored.

        Raises:
            OperationFailure: Always.
        """
        code = codes.pop(0) if len(codes) > 1 else codes[0]
        raise OperationFailure("refused", code)

    with monkeypatch.context() as patch:
        patch.setattr(DbDocumentConnector, "upsert_fields_in_root_object", _refuse)
        if storable:
            with pytest.raises(OperationFailure):
                broker.run_next()
        else:
            broker.run_next()
    assert "outputs" not in _run(runs)["run_log"]
    assert (_run(runs)["tracking"]["due"] is not None) is storable
    if storable:
        _pass_time(runs)
        assert task__resume_tracking.run() == 1
        broker.run_next()
        assert _run(runs)["run_log"]["outputs"] == {"out": 1}


def test_worker_looks_for_due_runs(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    """Workers queue due tracking from when they are ready to their shutdown."""
    calls: list[bool] = []

    def _resume(unmarked: bool) -> int:
        """Record a look for runs; the first one fails.

        Args:
            unmarked: Whether runs without mark are looked for.

        Returns:
            Number of runs.

        Raises:
            AutoReconnect: The first time.
        """
        calls.append(unmarked)
        if len(calls) == 1:
            raise AutoReconnect("down")
        if len(calls) == 3:
            worker_shutting_down.send(sender=None)
        return 0

    threads: list[Any] = []

    class _Thread(queue_tracking.Thread):
        """Thread that is recorded."""

        def start(self) -> None:
            """Start the thread."""
            threads.append(self)
            super().start()

    monkeypatch.setattr(queue_tracking, "Thread", _Thread)
    monkeypatch.setattr(queue_tracking, "RESUME_INTERVAL", 0)
    monkeypatch.setattr(queue_tracking, "task__resume_tracking", _resume)
    # only the handler of proWES
    assert queue_tracking._start_resuming in [
        receiver for _, receiver in worker_ready.receivers
    ]
    queue_tracking._start_resuming()
    threads[0].join(timeout=10)
    assert not threads[0].is_alive()
    assert threads[0].daemon
    # runs of earlier versions until the first success
    assert calls == [True, True, False]
    assert "could not be queued" in caplog.text


def test_worker_settings() -> None:
    """Workers load the module, and don't reserve tasks they can't run soon."""
    assert "pro_wes.tasks.queue_tracking" in celery.conf.include
    assert celery.conf.worker_prefetch_multiplier == 1


def test_queued_longer_than_interval() -> None:
    """Queued tasks have more time to start than workers wait between looks."""
    assert tracking.QUEUED_SECONDS > 10 * queue_tracking.RESUME_INTERVAL
