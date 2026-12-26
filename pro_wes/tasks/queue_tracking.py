"""Queuing of the tasks that track runs, also again after they were lost.

A task that tracks a run is lost if its worker is killed, and can't be queued
if the broker is unavailable. Each worker therefore looks for runs whose
tracking is due (cf. :py:mod:`pro_wes.utils.tracking`), once it is ready and
then every `RESUME_INTERVAL` seconds, in a thread of its main process, as the
processes of its pool may all be tracking runs.
"""

import logging
from threading import Event, Thread
from typing import Any

from celery.signals import worker_ready, worker_shutting_down
from foca import get_collection, get_custom_config
from kombu.exceptions import OperationalError
from pymongo.collection import Collection, ReturnDocument

from pro_wes.celery_worker import celery
from pro_wes.config_models import CustomConfig
from pro_wes.ga4gh.wes.models import State
from pro_wes.tasks.track_run_progress import task__track_run_progress
from pro_wes.utils.db_names import RUN_COLLECTION, RUN_DB
from pro_wes.utils.tracking import due_in, queued

logger = logging.getLogger(__name__)

RESUME_INTERVAL = 30
"""Seconds between two looks for runs whose tracking is due."""

_stop = Event()
"""Set when the worker shuts down."""


def queue_tracking(
    collection: Collection[dict[str, Any]], document: dict[str, Any]
) -> bool:
    """Queue the task that tracks a run, already marked as queued.

    If the broker is unavailable, tracking is marked as due, so that a worker
    queues it once the broker is back.

    Args:
        collection: Database collection of the runs.
        document: Run document, with at least `task_id` and `wes_endpoint`.

    Returns:
        Whether the task was queued.
    """
    endpoint = document["wes_endpoint"]
    # without time limit unless `timeout_job` is set
    options: dict[str, Any] = {}
    timeout_job = get_custom_config(CustomConfig).post_runs.timeout_job
    if timeout_job is not None:
        options["soft_time_limit"] = timeout_job
    try:
        task__track_run_progress.apply_async(
            None,
            {
                "remote_host": endpoint["host"],
                "remote_base_path": endpoint["base_path"],
                "remote_run_id": endpoint["run_id"],
                # required by workers of earlier versions (e.g., in a rolling
                # update); ignored, never a token
                "jwt": None,
            },
            task_id=document["task_id"],
            **options,
        )
    except OperationalError as exc:
        logger.error(
            "[%s] Tracking of the run not queued, as the broker is unavailable"
            " (%s); a worker queues it later",
            document["task_id"],
            exc,
        )
        # unless the task was queued after all, and holds the run
        collection.update_one(
            {"task_id": document["task_id"], "tracking.holder": None},
            {"$set": {"tracking.due": due_in(0)}},
        )
        return False
    return True


@celery.task(name="tasks.resume_tracking", ignore_result=True)
def task__resume_tracking(unmarked: bool = False) -> int:
    """Queue tracking again for all runs whose tracking is due.

    Each run is marked as queued before its task is queued, in one update, so
    that several workers don't queue it twice.

    Args:
        unmarked: Whether to queue tracking also for runs without mark that
            haven't ended (stored by earlier versions). They are all marked as
            due first, so that they are found again if the broker is
            unavailable.

    Returns:
        Number of runs whose tracking was queued.
    """
    collection = get_collection(RUN_DB, RUN_COLLECTION)
    if unmarked:
        collection.update_many(
            {
                "tracking": None,
                "task_id": {"$type": "string"},
                "run_log.state": {
                    "$nin": [state.value for state in State if state.is_finished]
                },
                "wes_endpoint.host": {"$type": "string"},
                "wes_endpoint.base_path": {"$type": "string"},
                "wes_endpoint.run_id": {"$type": "string"},
            },
            {"$set": {"tracking": {"holder": None, "due": due_in(0)}}},
        )
    due = {"tracking.due": {"$lte": due_in(0)}}
    count = 0
    while True:
        document = collection.find_one_and_update(
            due,
            {"$set": {"tracking": queued()}},
            projection={"task_id": True, "wes_endpoint": True},
            return_document=ReturnDocument.AFTER,
        )
        if document is None or not queue_tracking(collection, document):
            return count
        count += 1
        logger.warning("[%s] Tracking of the run queued again", document["task_id"])


def _resume_until_stopped() -> None:
    """Queue tracking that is due at regular intervals, until `_stop` is set.

    Runs without mark (stored by earlier versions) are looked for only until
    the first look has succeeded, as finding them reads all runs.
    """
    unmarked = True
    while not _stop.is_set():
        try:
            # called, not queued: runs in this thread, in the app context
            task__resume_tracking(unmarked=unmarked)
            unmarked = False
        except Exception:
            # e.g., the database is unavailable
            logger.exception("Runs whose tracking is due could not be queued")
        _stop.wait(RESUME_INTERVAL)


@worker_ready.connect(weak=False)
def _start_resuming(**_kwargs: Any) -> None:
    """Start to queue tracking that is due, once the worker is ready.

    Args:
        **_kwargs: Arguments of the signal; ignored.
    """
    _stop.clear()
    Thread(target=_resume_until_stopped, name="resume-tracking", daemon=True).start()


@worker_shutting_down.connect(weak=False)
def _stop_resuming(**_kwargs: Any) -> None:
    """Stop to queue tracking that is due when the worker shuts down.

    Args:
        **_kwargs: Arguments of the signal; ignored.
    """
    _stop.set()
