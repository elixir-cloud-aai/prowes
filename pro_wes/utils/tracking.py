"""Marks in run documents that say who tracks a run, and until when.

One Celery task tracks each run until it ends, and it is lost if its worker
is killed. Each run document therefore has a mark (`tracking`, cf.
:py:class:`pro_wes.ga4gh.wes.models.Tracking`) with the time when tracking is
to be queued again (`due`), and the task that holds the run (`holder`):

- queued: no holder; `due` is far enough ahead for the task to start
  (`QUEUED_SECONDS`);
- tracked: the task holds the run, and postpones `due` while it polls;
- ended: neither holder nor `due`.

All changes of holders are single updates of the document that check the
mark, so that no two tasks hold a run at the same time.
"""

from datetime import UTC, datetime, timedelta
import time
from typing import Any
from uuid import uuid4

from pymongo.collection import Collection

QUEUED_SECONDS = 3600
"""Seconds after which tracking that was queued, but didn't start, is queued
again (e.g., as the broker lost its data). Tasks may wait longer if all
workers are busy: then there is one more task, which ends at once if the run
is tracked, or has ended, when it starts."""

ENDED: dict[str, Any] = {"holder": None, "due": None}
"""Mark of runs that aren't to be tracked any longer."""


class TrackingTakenOver(Exception):
    """The task doesn't hold the run any longer."""


def due_in(seconds: float) -> datetime:
    """Get the time in a number of seconds.

    Args:
        seconds: Seconds from now.

    Returns:
        The time, in UTC.
    """
    return datetime.now(UTC) + timedelta(seconds=seconds)


def queued() -> dict[str, Any]:
    """Get the mark of a run whose tracking is queued.

    Returns:
        The mark.
    """
    return {"holder": None, "due": due_in(QUEUED_SECONDS)}


class TrackingHold:
    """Hold of a task on the run that it tracks.

    Attributes:
        collection: Database collection of the runs.
        task_id: Celery task identifier of the run.
        seconds: Seconds that the hold lasts unless it is extended.
        holder: Identifier of the hold: tasks that are queued again have the
            same task identifier.
    """

    def __init__(
        self, collection: Collection[dict[str, Any]], task_id: str, seconds: float
    ) -> None:
        """Class constructor; the run isn't held yet.

        Args:
            collection: Database collection of the runs.
            task_id: Celery task identifier of the run.
            seconds: Seconds that the hold lasts unless it is extended.
        """
        self.collection = collection
        self.task_id = task_id
        self.seconds = seconds
        self.holder = uuid4().hex
        self._extended_at = 0.0

    def take(self) -> bool:
        """Hold the run, unless another task does, or its tracking has ended.

        Returns:
            Whether the task holds the run.
        """
        self._extended_at = time.monotonic()
        result = self.collection.update_one(
            {
                "task_id": self.task_id,
                "$or": [
                    # stored by an earlier version
                    {"tracking": None},
                    {"tracking.holder": None, "tracking.due": {"$ne": None}},
                    {"tracking.due": {"$lte": due_in(0)}},
                ],
            },
            {"$set": {"tracking": {"holder": self.holder, "due": self._due()}}},
        )
        return result.matched_count == 1

    def extend(self) -> None:
        """Extend the hold, once a quarter of its time has passed.

        Raises:
            pro_wes.utils.tracking.TrackingTakenOver: The task doesn't hold
                the run any longer.
        """
        now = time.monotonic()
        if now - self._extended_at < self.seconds / 4:
            return
        result = self.collection.update_one(
            {"task_id": self.task_id, "tracking.holder": self.holder},
            {"$set": {"tracking.due": self._due()}},
        )
        if result.matched_count == 0:
            raise TrackingTakenOver
        self._extended_at = now

    def end(self) -> None:
        """Mark that the run isn't to be tracked any longer, if still held."""
        self.collection.update_one(
            {"task_id": self.task_id, "tracking.holder": self.holder},
            {"$set": {"tracking": ENDED}},
        )

    def _due(self) -> datetime:
        """Get the time until which the hold lasts if extended now.

        Returns:
            The time, in UTC.
        """
        return due_in(self.seconds)
