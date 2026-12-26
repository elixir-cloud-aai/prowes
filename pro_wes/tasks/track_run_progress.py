"""Celery background task to track the progress of workflow runs."""

import logging
from time import sleep
from typing import Any

from bson.errors import InvalidDocument
from celery import Task
from celery.exceptions import SoftTimeLimitExceeded
from foca import get_collection, get_custom_config
from pydantic import TypeAdapter, ValidationError
from pymongo.errors import OperationFailure

from pro_wes.celery_worker import celery
from pro_wes.config_models import CustomConfig
from pro_wes.exceptions import (
    EngineProblem,
    EngineRequestNotSent,
    EngineUnavailable,
    WesEndpointProblem,
)
from pro_wes.ga4gh.wes.client_wes import WesClient
from pro_wes.ga4gh.wes.models import (
    HIDE_INPUT,
    DbDocument,
    Log,
    RunStatus,
    State,
    TaskLog,
)
from pro_wes.ga4gh.wes.versions import (
    OLDEST,
    WesVersion,
    parse_supported,
    upgrade_run_log,
)
from pro_wes.utils.db import DbDocumentConnector
from pro_wes.utils.db_names import RUN_COLLECTION, RUN_DB
from pro_wes.utils.tracking import TrackingHold, TrackingTakenOver

logger = logging.getLogger(__name__)


@celery.task(
    name="tasks.track_run_progress",
    bind=True,
    ignore_result=True,
    track_started=True,
)
def task__track_run_progress(
    self: Task[Any, Any],
    remote_host: str,
    remote_base_path: str,
    remote_run_id: str,
    jwt: str | None = None,  # tasks queued by earlier versions; ignored
) -> str:
    """Relay workflow run request to remote WES and track run progress.

    The collection of the runs is taken from FOCA when the task runs, as
    FOCA replaces the MongoDB client of the worker after each fork (cf.
    :py:func:`foca.get_collection`). Run logs of the remote service are
    converted from the WES version that the run was forwarded in, as stored
    with the run (`wes_endpoint.wes_version`; the oldest supported version
    for runs stored without one, e.g., by earlier versions), so that the
    task's arguments are the same as before, and workers of earlier versions
    can track runs of later ones (e.g., in a rolling update).

    The task holds the run while it tracks it (cf.
    :py:mod:`pro_wes.utils.tracking`), and does nothing if another task
    holds the run or its tracking has ended. If its worker is killed, or it
    fails unexpectedly (e.g., the database is unavailable), it is queued
    again (cf. :py:mod:`pro_wes.tasks.queue_tracking`), and goes on from
    the stored state.

    Args:
        self: The bound task (`bind=True`).
        remote_host: Host at which the WES API is served that is processing
            this request; note that this should include the path information
            but *not* the base path path defined in the WES API specification;
            e.g., specify https://my.wes.com/api if the actual API is hosted at
            https://my.wes.com/api/ga4gh/wes/v1.
        remote_base_path: Override the default path suffix defined in the WES
            API specification, i.e., `/ga4gh/wes/v1`.
        remote_run_id: Workflow run identifier on remote WES service.
        jwt: Ignored: the client's token is never passed on to WES instances
            (kept for tasks queued by earlier versions, so that they still
            run after an upgrade).

    Returns:
        Task identifier.

    Raises:
        ValueError: The task has no identifier.
        pro_wes.exceptions.EngineUnavailable: The remote service is unavailable
            or is not a valid WES service.
        pro_wes.exceptions.EngineRequestNotSent: The backend list doesn't
            yield the WES instance of the run (e.g., it was removed from the
            config), so proWES has no credentials for it; nothing is sent,
            and the run state is set to `SYSTEM_ERROR`, unless the run has
            finished already.
        ValueError: The remote service sent too many invalid status
            responses.
        pro_wes.exceptions.EngineProblem: The remote service sent too many
            error responses.
        pro_wes.exceptions.WesEndpointProblem: The run document has no
            identifier of the run at the remote service; the run state is set
            to `SYSTEM_ERROR`.
        celery.exceptions.SoftTimeLimitExceeded: Tracking took longer than
            `custom.post_runs.timeout_job`; the run state is set to
            `SYSTEM_ERROR`, unless the run has finished already.
    """
    custom_config: CustomConfig = get_custom_config(CustomConfig)
    controller_config = custom_config.post_runs

    task_id = self.request.id
    if task_id is None:
        raise ValueError("Task has no identifier.")
    logger.info("[%s] Start processing...", task_id)

    hold = TrackingHold(
        collection=get_collection(RUN_DB, RUN_COLLECTION),
        task_id=task_id,
        seconds=_hold_seconds(custom_config),
    )
    db_client = DbDocumentConnector(
        collection=hold.collection,
        task_id=task_id,
        holder=hold.holder,
    )
    if not hold.take():
        logger.info("[%s] Run already tracked, or tracking ended", task_id)
        return task_id

    # a time limit (`custom.post_runs.timeout_job`) may be hit anywhere from
    # here on
    try:
        # from the stored state, unless none is known yet: tracking may have
        # been interrupted, also before the final run log was stored
        run_state = _stored_state(db_client=db_client) or State.UNKNOWN
        if run_state is State.UNKNOWN:
            db_client.update_run_state(state=State.INITIALIZING.value)

        # with the credentials of the WES instance's entry, looked up for
        # each request (fresh tokens for long runs); never the credentials
        # of another WES instance
        wes_client = _listed_client(
            db_client=db_client,
            hold=hold,
            host=remote_host,
            base_path=remote_base_path,
            attempts=controller_config.polling_attempts,
            wait=controller_config.polling_wait,
        )

        wes_version = _stored_wes_version(db_client=db_client)

        # fetch run log and upsert database document
        if not run_state.is_finished:
            document: DbDocument = _update_run_log(
                db_client=db_client,
                wes_client=wes_client,
                run_id=remote_run_id,
                timeout=controller_config.timeout_post,
                wes_version=wes_version,
            )

            # so that the state reported first is stored, also `UNKNOWN`
            run_state = State.INITIALIZING

        # track workflow run progress
        attempt: int = 1
        while not run_state.is_finished:
            sleep(controller_config.polling_wait)
            hold.extend()

            # ensure WES endpoint is available
            if document.wes_endpoint is None or document.wes_endpoint.run_id is None:
                db_client.set_system_error()
                raise WesEndpointProblem
            try:
                response = wes_client.get_run_status(
                    run_id=document.wes_endpoint.run_id,
                    timeout=custom_config.defaults.timeout,
                )
            except (EngineUnavailable, ValueError) as exc:
                # unavailable, or a response that is neither a status nor an
                # error (e.g., a state of a later WES version)
                if attempt <= controller_config.polling_attempts:
                    attempt += 1
                    logger.warning(exc, exc_info=True)
                    continue
                db_client.set_system_error()
                raise
            if not isinstance(response, RunStatus):
                if attempt <= controller_config.polling_attempts:
                    attempt += 1
                    logger.warning("Received error response: %s", response)
                    continue
                db_client.set_system_error()
                raise EngineProblem("Received too many error responses.")
            attempt = 1
            if response.state != run_state:
                run_state = response.state
                db_client.update_run_state(state=run_state.value)

        # fetch final run log and upsert database document
        hold.extend()
        _update_run_log(
            db_client=db_client,
            wes_client=wes_client,
            run_id=remote_run_id,
            timeout=controller_config.timeout_post,
            wes_version=wes_version,
        )
        hold.end()
    except TrackingTakenOver:
        logger.warning(
            "[%s] Run no longer tracked by this task: its hold expired", task_id
        )
        return task_id
    except (SoftTimeLimitExceeded, ValueError, EngineRequestNotSent):
        # tracking took longer than `custom.post_runs.timeout_job`, or can't
        # succeed (e.g., the stored document is invalid, or the WES instance
        # is no longer in the backend list); runs whose stored
        # state is final already (e.g., the limit is hit while the final run
        # log is read) keep it: the stored state is read, as the limit may be
        # hit between storing a state and tracking it
        if not _stored_state_is_finished(db_client=db_client):
            db_client.set_system_error()
        hold.end()
        raise

    logger.info("[%s] Processing completed.", task_id)
    return task_id


def _hold_seconds(config: CustomConfig) -> float:
    """Get the time that a task may hold a run without extending the hold.

    Args:
        config: Custom configuration.

    Returns:
        Twice the longest time between two extensions, in seconds: a wait and
            one request to the WES instance, with all its tries; and a margin.
    """
    retry = config.wes.retry
    timeout = max(config.defaults.timeout, config.post_runs.timeout_post)
    request = retry.attempts * (timeout + retry.max_backoff)
    return 2 * (config.post_runs.polling_wait + request) + 30


def _listed_client(
    db_client: DbDocumentConnector,
    hold: TrackingHold,
    host: str,
    base_path: str,
    attempts: int,
    wait: float,
) -> WesClient:
    """Get a client of the WES instance of a run, if the backend list yields it.

    Looked up again, up to `attempts` more times, after waits of `wait`
    seconds, as the list may not yield it for a while (e.g., a registry that
    can't be read yet, after the worker started).

    Args:
        db_client: Connector to the run document.
        hold: Hold of the task on the run, extended before each lookup.
        host: Base URL of the WES instance.
        base_path: Path of its WES API.
        attempts: Further lookups after the first.
        wait: Seconds between lookups.

    Returns:
        The client.

    Raises:
        pro_wes.exceptions.EngineRequestNotSent: The backend list doesn't
            yield the WES instance (reason `no_credentials`).
    """
    attempt = 1
    while True:
        hold.extend()
        wes_client = WesClient(host=host, base_path=base_path)
        try:
            wes_client.require_listed()
        except EngineRequestNotSent:
            if attempt <= attempts:
                attempt += 1
                logger.warning(
                    "[%s] WES instance %s of the run is not in the backend"
                    " list (`custom.wes.backends`); looking it up again",
                    db_client.task_id,
                    host,
                )
                sleep(wait)
                continue
            logger.error(
                "[%s] WES instance %s of the run is not in the backend list"
                " (`custom.wes.backends`): the run can't be tracked without"
                " its credentials",
                db_client.task_id,
                host,
            )
            raise
        return wes_client


def _stored_wes_version(db_client: DbDocumentConnector) -> WesVersion:
    """Get the WES version that a run was forwarded in, as stored.

    Args:
        db_client: Connector to the run document.

    Returns:
        The stored version; the oldest supported one if the run, or its
            version, is missing or not supported.
    """
    document = db_client.collection.find_one(
        filter={"task_id": db_client.task_id},
        projection={"wes_endpoint.wes_version": True, "_id": False},
    )
    endpoint = (document or {}).get("wes_endpoint")
    value = endpoint.get("wes_version") if isinstance(endpoint, dict) else None
    return parse_supported(value) or OLDEST


def _stored_state_is_finished(db_client: DbDocumentConnector) -> bool:
    """Check whether the stored state of a run is final.

    Args:
        db_client: Connector to the run document.

    Returns:
        Whether the stored state is final; `False` if the run, or its state,
            is missing or invalid.
    """
    state = _stored_state(db_client=db_client)
    return state is not None and state.is_finished


def _stored_state(db_client: DbDocumentConnector) -> State | None:
    """Get the stored state of a run.

    Args:
        db_client: Connector to the run document.

    Returns:
        The stored state; `None` if the run, or its state, is missing or
            invalid.
    """
    document = db_client.collection.find_one(
        filter={"task_id": db_client.task_id},
        projection={"run_log.state": True, "_id": False},
    )
    if document is None:
        return None
    try:
        return State(document["run_log"]["state"])
    except (KeyError, TypeError, ValueError):
        return None


# Fields of remote run logs that are stored, with their types (cf.
# `pro_wes.ga4gh.wes.models.RunLog`); other fields (e.g., those of later WES
# versions) are left out
RUN_LOG_FIELDS: dict[str, TypeAdapter[Any]] = {
    "outputs": TypeAdapter(dict[str, Any] | None, config=HIDE_INPUT),
    "run_log": TypeAdapter(Log | None, config=HIDE_INPUT),
    "task_logs": TypeAdapter(list[TaskLog | Log] | None, config=HIDE_INPUT),
}

# Fields of `TaskLog` that task logs keep where they are strings, also if
# they are no `TaskLog` (e.g., without name) and so validated as `Log`
TASK_LOG_STRING_FIELDS = ("id", "tes_uri")


def _keep_task_fields(raw: Any, dumped: Any) -> Any:
    """Add the string fields of `TaskLog` to task logs stored as `Log`.

    Args:
        raw: Task logs as the remote WES sent them, valid (a list of
            objects, or `None`).
        dumped: Task logs as validated and dumped (cf. `RUN_LOG_FIELDS`).

    Returns:
        The dumped task logs, each with the identifier and TES URI that the
        remote WES sent, if they are strings.
    """
    for raw_log, log in zip(raw or [], dumped or [], strict=True):
        for name in TASK_LOG_STRING_FIELDS:
            value = raw_log.get(name)
            if isinstance(value, str) and log.get(name) is None:
                log[name] = value
    return dumped


def _update_run_log(
    db_client: DbDocumentConnector,
    wes_client: WesClient,
    run_id: str,
    timeout: float,
    wes_version: WesVersion,
) -> DbDocument:
    """Fetch the run log from the remote WES and store it in the run document.

    Only the outputs, the log of the workflow engine and the task logs of the
    remote run log are stored, each if it is valid: its state is tracked via
    status requests, its run identifier is that of the remote WES (the run
    keeps its own), and its run request is left out (cwl-WES sends one that
    doesn't conform to the model). Task logs keep the identifier and TES URI
    of `TaskLog` (WES 1.1.0) where the remote WES sends them as strings, also
    in logs that are no `TaskLog` (e.g., without name); a
    `task_logs_url` is not kept, as proWES serves the tasks of every run
    under its own URL. Run logs are informational: if the remote
    WES is unavailable, or a field is invalid or can't be stored (cf.
    `_store_run_log`), a warning is logged, and the state of the run is left
    as it is.

    Args:
        db_client: Connector to the run document.
        wes_client: Client of the remote WES.
        run_id: Workflow run identifier on remote WES service.
        timeout: Timeout of the request, in seconds.
        wes_version: WES version of the remote WES; the run log is converted
            from it to the WES version of proWES.

    Returns:
        Run document, updated if any field was stored.
    """
    try:
        response = wes_client.get_run(run_id=run_id, timeout=timeout)
    except EngineUnavailable as exc:
        logger.warning(
            "[%s] Run log of remote run '%s' not available: %s",
            db_client.task_id,
            run_id,
            exc,
        )
        return db_client.get_document()
    response = upgrade_run_log(response, wes_version)
    fields: dict[str, Any] = {}
    for key, adapter in RUN_LOG_FIELDS.items():
        if key not in response:
            continue
        try:
            fields[key] = adapter.dump_python(adapter.validate_python(response[key]))
            if key == "task_logs":
                fields[key] = _keep_task_fields(response[key], fields[key])
        except ValidationError as exc:
            logger.warning(
                "[%s] Invalid field '%s' of the run log of remote run '%s' not"
                " stored: %s",
                db_client.task_id,
                key,
                run_id,
                exc,
            )
    if not fields:
        return db_client.get_document()
    return _store_run_log(db_client=db_client, fields=fields)


# Errors of the MongoDB client for fields that can't be stored: documents that
# are too large, integers above 64 bits, and strings that can't be encoded
UNSTORABLE = (InvalidDocument, OverflowError, UnicodeError)

# Error codes of the MongoDB server for such fields: documents that are nested
# too deeply (15) or too large (10334, 17419), and, before MongoDB 5.0, names
# with `$` (52) or `.` (57)
UNSTORABLE_CODES = (15, 52, 57, 10334, 17419)


def _is_unstorable(exc: Exception) -> bool:
    """Check whether an error means that MongoDB can't store the values.

    Args:
        exc: Error of an update.

    Returns:
        `False` for errors that may not occur again (e.g., missing rights).
    """
    if isinstance(exc, OperationFailure):
        return exc.code in UNSTORABLE_CODES
    return isinstance(exc, UNSTORABLE)


def _store_run_log(
    db_client: DbDocumentConnector, fields: dict[str, Any]
) -> DbDocument:
    """Store fields of a run log, or those that MongoDB can store.

    If MongoDB can't store all of them (e.g., the document would be larger
    than 16 MiB), they are stored one by one, and a warning is logged for
    each that can't be stored.

    Args:
        db_client: Connector to the run document.
        fields: Fields of the run log, with their values.

    Returns:
        Updated run document.
    """
    try:
        return db_client.upsert_fields_in_root_object(root="run_log", **fields)
    except (OperationFailure, *UNSTORABLE) as error:
        if not _is_unstorable(error):
            raise
        for name, value in fields.items():
            try:
                db_client.upsert_fields_in_root_object(root="run_log", **{name: value})
            except (OperationFailure, *UNSTORABLE) as exc:
                if not _is_unstorable(exc):
                    raise
                # not the message, which may hold values
                logger.warning(
                    "[%s] Field '%s' of the run log can't be stored: %s",
                    db_client.task_id,
                    name,
                    type(exc).__name__,
                )
    return db_client.get_document()
