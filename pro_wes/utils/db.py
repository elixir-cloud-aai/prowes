"""Utility functions for MongoDB document insertion, updates and retrieval."""

from collections.abc import Mapping
import logging
from typing import Any

from pymongo.collection import Collection, ReturnDocument

from pro_wes.ga4gh.wes.models import STORED_CONTEXT, DbDocument, State
from pro_wes.utils.tracking import ENDED, TrackingTakenOver, queued

logger = logging.getLogger(__name__)


class DbDocumentConnector:
    """MongoDB connector to a given `pro_wes.ga4gh.wes.models.DbDocument` document.

    Args:
        collection: Database collection.
        task_id: Celery task identifier.
        holder: Holder of the run (cf. :py:mod:`pro_wes.utils.tracking`), for
            the task that tracks it: run states and logs are then only stored
            as long as it holds the run. By default, they are always stored.
    """

    def __init__(
        self,
        collection: Collection[dict[str, Any]],
        task_id: str,
        holder: str | None = None,
    ) -> None:
        """Class constructor."""
        self.collection: Collection[dict[str, Any]] = collection
        self.task_id: str = task_id
        self.holder: str | None = holder

    def get_document(
        self,
        projection: Mapping[str, Any] | None = None,
    ) -> DbDocument:
        """Get document associated with task.

        Args:
            projection: A projection object indicating which fields of the
                document to return. By default, all fields except the MongoDB
                identifier `_id` are returned.

        Returns:
            Instance of `pro_wes.ga4gh.wes.models.DbDocument` associated with
                the task.

        Raises:
            ValueError: Returned document does not conform to schema.
        """
        if projection is None:
            projection = {"_id": False}

        document_unvalidated = self.collection.find_one(
            filter={"task_id": self.task_id},
            projection=projection,
        )
        return self._validated(document_unvalidated)

    def update_run_state(
        self,
        state: str = "UNKNOWN",
    ) -> None:
        """Update run status.

        For states of the run as known to proWES (e.g., reported by the WES
        instance); clears the mark of `SYSTEM_ERROR`s set by proWES itself
        (cf. `set_system_error()`).

        Args:
            state: New run status; one of `pro_wes.ga4gh.wes.models.State`.

        Raises:
            ValueError: The state is not a known run state.
        """
        try:
            State(state)
        except Exception as exc:
            raise ValueError(f"Unknown state: {state}") from exc
        self._set_state(state=state, system_error_by_prowes=False)

    def set_system_error(self) -> None:
        """Set the run status to `SYSTEM_ERROR`, as set by proWES itself.

        For runs that fail in proWES (e.g., the run request can't be sent) or
        that proWES loses track of, without knowing their state at the WES
        instance; such runs can still be canceled if they have a remote run,
        but aren't tracked any longer.
        """
        self._set_state(
            state=State.SYSTEM_ERROR.value,
            system_error_by_prowes=True,
            tracking=ENDED,
        )

    def set_remote_run(self, run_id: str) -> DbDocument:
        """Store the identifier of the remote run, and mark tracking as queued.

        In one update, so that a worker tracks the run even if the app ends
        before it has queued the task.

        Args:
            run_id: Identifier of the run at the WES instance.

        Returns:
            Updated document.

        Raises:
            ValueError: The updated document does not conform to the schema.
        """
        document = self.collection.find_one_and_update(
            {"task_id": self.task_id},
            {"$set": {"wes_endpoint.run_id": run_id, "tracking": queued()}},
            return_document=ReturnDocument.AFTER,
        )
        return self._validated(document)

    def _set_state(
        self, *, state: str, system_error_by_prowes: bool, **fields: Any
    ) -> None:
        """Store the run status, and whether proWES set it to `SYSTEM_ERROR`.

        Not stored if another task holds the run by now (cf. `holder`).

        Args:
            state: New run status; one of `pro_wes.ga4gh.wes.models.State`.
            system_error_by_prowes: Whether proWES itself set the state to
                `SYSTEM_ERROR`.
            **fields: Further fields to set.
        """
        result = self.collection.update_one(
            self._query(),
            {
                "$set": {
                    "run_log.state": state,
                    "system_error_by_prowes": system_error_by_prowes,
                    **fields,
                }
            },
        )
        if self.holder is not None and result.matched_count == 0:
            logger.warning(
                "[%s] State %s not stored: the task no longer holds the run",
                self.task_id,
                state,
            )
            return
        logger.info("[%s] %s", self.task_id, state)

    def _query(self) -> dict[str, Any]:
        """Get the filter of updates by the holder of the run, if there is one.

        Returns:
            The filter.
        """
        query = {"task_id": self.task_id}
        if self.holder is not None:
            query["tracking.holder"] = self.holder
        return query

    def upsert_fields_in_root_object(
        self,
        root: str,
        **kwargs: Any,
    ) -> DbDocument:
        """Insert or update fields in the same root object.

        Args:
            root: Root object of the fields.
            **kwargs: Fields to insert or update, with their values.

        Returns:
            Updated document.

        Raises:
            pro_wes.utils.tracking.TrackingTakenOver: Another task holds the
                run by now (cf. `holder`); nothing is stored.
            ValueError: The updated document does not conform to the schema.
        """
        document_unvalidated = self.collection.find_one_and_update(
            self._query(),
            {"$set": {".".join([root, key]): value for (key, value) in kwargs.items()}},
            return_document=ReturnDocument.AFTER,
        )
        if self.holder is not None and document_unvalidated is None:
            raise TrackingTakenOver
        return self._validated(document_unvalidated)

    def _validated(self, document: Mapping[str, Any] | None) -> DbDocument:
        """Validate a document as read from the database.

        Args:
            document: Document, or `None` if there is none.

        Returns:
            The document as model.

        Raises:
            ValueError: The document is missing or does not conform to the
                schema; the message, which is logged, names the task, not the
                values of the document (e.g., workflow parameters).
        """
        try:
            return DbDocument.model_validate(document, context=STORED_CONTEXT)
        except Exception as exc:
            raise ValueError(
                f"Database document of task {self.task_id} does not conform to schema"
            ) from exc
