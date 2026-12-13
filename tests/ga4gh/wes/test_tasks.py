"""Tests of the task endpoints of WES 1.1.0 and `task_logs_url` of run logs.

`GET /runs/{run_id}/tasks` and `GET /runs/{run_id}/tasks/{task_id}`
(`WorkflowRuns.list_tasks` and `WorkflowRuns.get_task`): asked at WES
instances of WES 1.1, whose answers are replaced by canned HTTP responses
(the WES client reads them), else answered from the stored task logs.
"""

from collections.abc import Callable
from json import dumps
from typing import Any

from foca.testing import Client
from foca.utils.http import HttpResponse
from pymongo import MongoClient
import pytest

from pro_wes.app import init_app
from pro_wes.exceptions import (
    EngineOutcomeUnknown,
    EngineRequestNotSent,
    EngineUnavailable,
    TaskNotFound,
)
from pro_wes.ga4gh.wes.client_wes import WesClient
from pro_wes.ga4gh.wes.workflow_runs import WorkflowRuns
from pro_wes.utils.db_names import RUN_COLLECTION, RUN_DB
from tests.conftest import BACKEND_URL, OWNER, TokenClient

BASE_PATH = "/ga4gh/wes/v1"
RUN_ID = "TASKS1"
REMOTE_RUN_ID = "REMOTE/1"
# the remote run identifier as one path segment
REMOTE_SEGMENT = "REMOTE%2F1"
PUBLIC_URL = "https://prowes.example.org"
# WES endpoint of a run at a WES instance of WES 1.1 that the backend list
# doesn't yield (e.g., removed from the config after the run)
UNLISTED_ENDPOINT: dict[str, Any] = {
    "host": "https://gone.example.org",
    "base_path": "/ga4gh/wes/v1",
    "run_id": REMOTE_RUN_ID,
    "wes_version": "1.1",
}

# Task logs of a WES instance of WES 1.1.0
TASK_LOGS: list[dict[str, Any]] = [
    {"id": "t1", "name": "align", "cmd": ["bwa"], "exit_code": 0},
    {"id": "t2", "name": "sort", "tes_uri": "https://tes.example.org/v1/tasks/2"},
]

# Task logs as stored: of WES 1.1.0 (with identifiers) and of WES 1.0 (logs
# without identifiers, one without name)
STORED_TASK_LOGS: list[dict[str, Any]] = [
    {"id": "t1", "name": "align", "cmd": ["bwa"], "exit_code": 0},
    {"name": "sort", "cmd": ["samtools"], "stdout": "https://x.example.org/o"},
    {"cmd": ["echo"], "exit_code": None},
]

# The stored task logs as tasks: as some have identifiers, logs without get
# their position with prefix `pos-` as identifier, and that as name if they
# have none
STORED_TASKS: list[dict[str, Any]] = [
    {"id": "t1", "name": "align", "cmd": ["bwa"], "exit_code": 0},
    {
        "id": "pos-1",
        "name": "sort",
        "cmd": ["samtools"],
        "stdout": "https://x.example.org/o",
    },
    {"id": "pos-2", "name": "pos-2", "cmd": ["echo"]},
]


def _insert(
    mongodb: MongoClient[dict[str, Any]],
    wes_version: str | None = "1.1",
    owner: str = OWNER,
    **fields: Any,
) -> None:
    """Store a run with a remote run and the task logs `STORED_TASK_LOGS`.

    Args:
        mongodb: Database of the test.
        wes_version: WES version of its WES instance, as stored; none if
            `None`.
        owner: Owner of the run.
        **fields: Further fields of the WES endpoint of the run, or of the
            document (`wes_endpoint` replaces it).
    """
    wes_endpoint: dict[str, Any] = {
        "host": BACKEND_URL,
        "base_path": "/ga4gh/wes/v1",
        "run_id": REMOTE_RUN_ID,
    }
    if wes_version is not None:
        wes_endpoint["wes_version"] = wes_version
    document: dict[str, Any] = {
        "user_id": owner,
        "run_log": {
            "run_id": RUN_ID,
            "state": "COMPLETE",
            "task_logs": STORED_TASK_LOGS,
        },
        "wes_endpoint": wes_endpoint,
    }
    document.update(fields)
    mongodb[RUN_DB][RUN_COLLECTION].insert_one(document)


def _answer(
    monkeypatch: pytest.MonkeyPatch, status: int, body: Any
) -> list[tuple[str, str]]:
    """Let the remote WES answer every request with a canned HTTP response.

    Args:
        monkeypatch: Monkeypatch fixture of the test.
        status: HTTP status of the response.
        body: Body of the response, as is if bytes, else encoded as JSON.

    Returns:
        Method and path (with query) of the requests sent, in order.
    """
    requests: list[tuple[str, str]] = []
    content = body if isinstance(body, bytes) else dumps(body).encode()

    def _send(
        _self: WesClient, method: str, path: str, *_args: Any, **_kwargs: Any
    ) -> HttpResponse:
        """Record a request and answer it.

        Args:
            _self: WES client; ignored.
            method: HTTP method.
            path: Path of the endpoint.
            *_args: Further arguments; ignored.
            **_kwargs: Further keyword arguments; ignored.

        Returns:
            Canned response.
        """
        requests.append((method, path))
        return HttpResponse(status=status, content=content)

    monkeypatch.setattr(WesClient, "_send", _send)
    return requests


def _never_sent(monkeypatch: pytest.MonkeyPatch) -> None:
    """Fail on any request to a remote WES.

    Args:
        monkeypatch: Monkeypatch fixture of the test.
    """

    def _send(*_args: Any, **_kwargs: Any) -> HttpResponse:
        """Fail.

        Args:
            *_args: Positional arguments; ignored.
            **_kwargs: Keyword arguments; ignored.

        Raises:
            AssertionError: Always.
        """
        raise AssertionError("request sent to the remote WES")

    monkeypatch.setattr(WesClient, "_send", _send)


def _tasks(client: Client, query: str = "") -> Any:
    """Send `GET /runs/RUN_ID/tasks`.

    Args:
        client: Test client of the app.
        query: Query string, without `?`.

    Returns:
        Response.
    """
    suffix = f"?{query}" if query else ""
    return client.get(f"{BASE_PATH}/runs/{RUN_ID}/tasks{suffix}")


# Problem details of errors of the remote WES that proWES passes on
PASSED_ON: dict[int, dict[str, Any]] = {
    400: {"title": "Bad request", "detail": "The request is malformed."},
}
REMOTE_REFUSED: dict[str, Any] = {
    "title": "Internal server error",
    "detail": "The remote WES service answered with an error.",
    "status": 500,
}
INVALID_RESPONSE: dict[str, Any] = {
    "title": "Internal server error",
    "detail": "The remote WES service sent an invalid response.",
    "status": 500,
}
# The WES instance refused the credentials of proWES (`401`, `403`): a
# server-side problem, not one of the client's credentials
CREDENTIALS_REFUSED: dict[str, Any] = {
    "title": "Internal server error",
    "detail": "The remote WES service refused the credentials of proWES.",
    "status": 500,
}
TASK_NOT_FOUND: dict[str, Any] = {
    "title": "Not found",
    "detail": "The requested task wasn't found.",
    "status": 404,
}


def test_list_tasks_remote(
    foca_client: Client,
    mongodb: MongoClient[dict[str, Any]],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Tasks of runs at WES 1.1 are listed there; page tokens are passed on.

    Page tokens of the WES instance get the prefix `remote:`, which proWES
    strips before sending them back to it.
    """
    _insert(mongodb)
    page = {"task_logs": TASK_LOGS, "next_page_token": "remote token"}
    requests = _answer(monkeypatch, 200, page)
    response = _tasks(foca_client, "page_size=2&page_token=remote:a%26b")
    assert response.status_code == 200
    assert response.json() == {**page, "next_page_token": "remote:remote token"}
    assert requests == [
        ("GET", f"/runs/{REMOTE_SEGMENT}/tasks?page_size=2&page_token=a%26b")
    ]


def test_list_tasks_remote_unprefixed_token(
    foca_client: Client,
    mongodb: MongoClient[dict[str, Any]],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Page tokens without prefix are the WES instance's, sent as they are."""
    _insert(mongodb)
    requests = _answer(monkeypatch, 200, {"task_logs": TASK_LOGS[:1]})
    assert _tasks(foca_client, "page_token=p2").status_code == 200
    assert requests == [
        ("GET", f"/runs/{REMOTE_SEGMENT}/tasks?page_size=5&page_token=p2")
    ]


def test_list_tasks_remote_token_like_stored(
    foca_client: Client,
    mongodb: MongoClient[dict[str, Any]],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Page tokens of the WES instance like those of proWES go back to it.

    A WES instance's `stored:5` is returned as `remote:stored:5`, and sent
    back as `stored:5`, never read as a page of the stored task logs.
    """
    _insert(mongodb)
    requests = _answer(
        monkeypatch, 200, {"task_logs": TASK_LOGS[:1], "next_page_token": "stored:5"}
    )
    first = _tasks(foca_client).json()
    assert first["next_page_token"] == "remote:stored:5"  # noqa: S105
    second = _tasks(foca_client, "page_token=remote:stored:5").json()
    assert second["task_logs"] == TASK_LOGS[:1]
    assert requests[1] == (
        "GET",
        f"/runs/{REMOTE_SEGMENT}/tasks?page_size=5&page_token=stored%3A5",
    )


def test_list_tasks_remote_defaults(
    foca_client: Client,
    mongodb: MongoClient[dict[str, Any]],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Without parameters, the default page size is asked for, without token.

    Responses without `next_page_token` are the last page.
    """
    _insert(mongodb)
    requests = _answer(monkeypatch, 200, {"task_logs": TASK_LOGS[:1]})
    response = _tasks(foca_client)
    assert response.json() == {"task_logs": TASK_LOGS[:1], "next_page_token": ""}
    assert requests == [("GET", f"/runs/{REMOTE_SEGMENT}/tasks?page_size=5")]


@pytest.mark.parametrize(
    ("page_size", "code"), [(0, "too-small"), (101, "too-large"), (-1, "too-small")]
)
def test_list_tasks_page_size_refused(
    foca_client: Client,
    mongodb: MongoClient[dict[str, Any]],
    monkeypatch: pytest.MonkeyPatch,
    page_size: int,
    code: str,
) -> None:
    """Page sizes out of the bounds of `GET /runs` get `400`, unsent."""
    _insert(mongodb)
    _never_sent(monkeypatch)
    response = _tasks(foca_client, f"page_size={page_size}")
    assert response.status_code == 400
    assert [error["code"] for error in response.json()["errors"]] == [code]


def test_list_tasks_remote_too_many(
    foca_client: Client,
    mongodb: MongoClient[dict[str, Any]],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Pages with more tasks than asked for are invalid responses (`500`)."""
    _insert(mongodb)
    _answer(monkeypatch, 200, {"task_logs": TASK_LOGS, "next_page_token": ""})
    response = _tasks(foca_client, "page_size=1")
    assert response.json() == INVALID_RESPONSE


@pytest.mark.parametrize(
    "body",
    [
        {"task_logs": [{"name": "no identifier"}]},
        {"task_logs": "not a list"},
        ["not", "an", "object"],
    ],
    ids=["task without identifier", "no list", "no object"],
)
def test_list_tasks_remote_invalid(
    foca_client: Client,
    mongodb: MongoClient[dict[str, Any]],
    monkeypatch: pytest.MonkeyPatch,
    body: Any,
) -> None:
    """Successful responses that are no task list get `500`."""
    _insert(mongodb)
    _answer(monkeypatch, 200, body)
    assert _tasks(foca_client).json() == INVALID_RESPONSE


@pytest.mark.parametrize(
    ("status", "expected"),
    [
        (400, {**PASSED_ON[400], "status": 400}),
        (401, CREDENTIALS_REFUSED),
        (403, CREDENTIALS_REFUSED),
        *((status, REMOTE_REFUSED) for status in (409, 500, 502, 503)),
    ],
)
def test_list_tasks_remote_error(
    foca_client: Client,
    mongodb: MongoClient[dict[str, Any]],
    monkeypatch: pytest.MonkeyPatch,
    status: int,
    expected: dict[str, Any],
) -> None:
    """Errors of the remote WES: `400` passed on, others `500`.

    `401` and `403` refuse the credentials of proWES (never the client's,
    which are not sent), so the client gets no `401` or `403` for them.
    """
    _insert(mongodb)
    _answer(monkeypatch, status, {"msg": "refused", "status_code": status})
    response = _tasks(foca_client)
    assert response.status_code == expected["status"]
    assert response.json() == expected


@pytest.mark.parametrize(
    "error",
    [
        EngineUnavailable("unavailable"),
        EngineRequestNotSent("TLS handshake failed", reason="tls_error"),
        EngineOutcomeUnknown("response timed out", reason="read_timeout"),
    ],
    ids=["unavailable", "not sent", "outcome unknown"],
)
def test_list_tasks_remote_unavailable(
    foca_client: Client,
    mongodb: MongoClient[dict[str, Any]],
    monkeypatch: pytest.MonkeyPatch,
    error: EngineUnavailable,
) -> None:
    """Requests that don't reach the remote WES get `500`."""
    _insert(mongodb)

    def _unavailable(*_args: Any, **_kwargs: Any) -> None:
        """Fail like an unreachable WES.

        Args:
            *_args: Positional arguments; ignored.
            **_kwargs: Keyword arguments; ignored.

        Raises:
            EngineUnavailable: Always.
        """
        raise error

    monkeypatch.setattr(WesClient, "_send", _unavailable)
    assert _tasks(foca_client).json() == {
        "title": "Internal server error",
        "detail": "Could not reach remote WES service.",
        "status": 500,
    }


def test_list_tasks_remote_no_json(
    foca_client: Client,
    mongodb: MongoClient[dict[str, Any]],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Successful responses that are no JSON get `500`."""
    _insert(mongodb)
    _answer(monkeypatch, 200, b"<html>tasks</html>")
    assert _tasks(foca_client).json()["detail"] == "Could not reach remote WES service."


@pytest.mark.parametrize("status", [404, 405, 501])
def test_list_tasks_not_served_remotely(
    foca_client: Client,
    mongodb: MongoClient[dict[str, Any]],
    monkeypatch: pytest.MonkeyPatch,
    status: int,
) -> None:
    """Runs whose WES instance doesn't serve tasks get the stored task logs."""
    _insert(mongodb)
    requests = _answer(monkeypatch, status, b"not found")
    response = _tasks(foca_client)
    assert response.status_code == 200
    assert response.json() == {"task_logs": STORED_TASKS, "next_page_token": ""}
    assert len(requests) == 1


@pytest.mark.parametrize("wes_version", ["1.0", None, "9.9"])
def test_list_tasks_stored(
    foca_client: Client,
    mongodb: MongoClient[dict[str, Any]],
    monkeypatch: pytest.MonkeyPatch,
    wes_version: str | None,
) -> None:
    """Runs at WES 1.0 (or of unknown version) get the stored task logs, unsent."""
    _insert(mongodb, wes_version=wes_version)
    _never_sent(monkeypatch)
    response = _tasks(foca_client)
    assert response.status_code == 200
    assert response.json() == {"task_logs": STORED_TASKS, "next_page_token": ""}


@pytest.mark.parametrize(
    "wes_endpoint",
    [
        None,
        {"host": BACKEND_URL, "base_path": "/ga4gh/wes/v1", "wes_version": "1.1"},
        {"host": BACKEND_URL, "run_id": "R", "base_path": None, "wes_version": "1.1"},
        {"host": "", "base_path": "", "run_id": "R", "wes_version": "1.1"},
    ],
    ids=["no WES endpoint", "no remote run", "no base path", "no host"],
)
def test_list_tasks_without_remote_run(
    foca_client: Client,
    mongodb: MongoClient[dict[str, Any]],
    monkeypatch: pytest.MonkeyPatch,
    wes_endpoint: dict[str, Any] | None,
) -> None:
    """Runs without remote run (e.g., never forwarded) get the stored task logs."""
    _insert(mongodb, wes_endpoint=wes_endpoint)
    _never_sent(monkeypatch)
    assert _tasks(foca_client).json()["task_logs"] == STORED_TASKS


def test_list_tasks_unlisted_backend(
    foca_client: Client,
    mongodb: MongoClient[dict[str, Any]],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Runs at a WES instance no longer listed get the stored task logs, unsent.

    proWES has no credentials for a WES instance that the backend list no
    longer yields (e.g., removed from the config).
    """
    _insert(mongodb, wes_endpoint={**UNLISTED_ENDPOINT})
    _never_sent(monkeypatch)
    response = _tasks(foca_client)
    assert response.status_code == 200
    assert response.json() == {"task_logs": STORED_TASKS, "next_page_token": ""}


def test_get_task_unlisted_backend(
    foca_client: Client,
    mongodb: MongoClient[dict[str, Any]],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Tasks of runs at a WES instance no longer listed are the stored ones."""
    _insert(mongodb, wes_endpoint={**UNLISTED_ENDPOINT})
    _never_sent(monkeypatch)
    response = foca_client.get(f"{BASE_PATH}/runs/{RUN_ID}/tasks/t1")
    assert response.status_code == 200
    assert response.json() == STORED_TASKS[0]


def test_list_tasks_stored_pages(
    foca_client: Client,
    mongodb: MongoClient[dict[str, Any]],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Stored task logs are paged; tokens are prefixed positions; the last has none."""
    _insert(mongodb, wes_version="1.0")
    _never_sent(monkeypatch)
    first = _tasks(foca_client, "page_size=2").json()
    assert first == {"task_logs": STORED_TASKS[:2], "next_page_token": "stored:2"}
    second = _tasks(foca_client, "page_size=2&page_token=stored:2").json()
    assert second == {"task_logs": STORED_TASKS[2:], "next_page_token": ""}
    beyond = _tasks(foca_client, "page_token=stored:7").json()
    assert beyond == {"task_logs": [], "next_page_token": ""}


def test_list_tasks_stored_token_not_sent(
    foca_client: Client,
    mongodb: MongoClient[dict[str, Any]],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Page tokens of stored task logs are never sent to the WES instance.

    E.g., after a WES 1.1 instance answered the first page with `404`: the
    next pages are read from the stored task logs, unsent.
    """
    _insert(mongodb)
    _never_sent(monkeypatch)
    page = _tasks(foca_client, "page_size=2&page_token=stored:2").json()
    assert page == {"task_logs": STORED_TASKS[2:], "next_page_token": ""}


@pytest.mark.parametrize("wes_version", ["1.0", "1.1"])
@pytest.mark.parametrize("page_token", ["2", "remote%20token", "remote:p2"])
def test_list_tasks_stored_remote_token(
    foca_client: Client,
    mongodb: MongoClient[dict[str, Any]],
    monkeypatch: pytest.MonkeyPatch,
    wes_version: str,
    page_token: str,
) -> None:
    """Page tokens of a WES instance that reach the stored task logs get `400`.

    E.g., the WES instance served the first pages, but no longer serves
    tasks (`404`): paging restarts from the stored task logs.
    """
    _insert(mongodb, wes_version=wes_version)
    _answer(monkeypatch, 404, b"not found")
    response = _tasks(foca_client, f"page_token={page_token}")
    assert response.status_code == 400
    [error] = response.json()["errors"]
    assert error["parameter"] == "page_token"
    assert "restart" in error["detail"]


@pytest.mark.parametrize(
    "page_token",
    ["stored:zzz", "stored:-1", "stored:1.0", "stored:%EF%BC%91", "stored:1234567890"],
)
def test_list_tasks_stored_invalid_page_token(
    foca_client: Client,
    mongodb: MongoClient[dict[str, Any]],
    monkeypatch: pytest.MonkeyPatch,
    page_token: str,
) -> None:
    """Malformed page tokens of stored task logs get `400`, not echoed."""
    _insert(mongodb, wes_version="1.0")
    _never_sent(monkeypatch)
    response = _tasks(foca_client, f"page_token={page_token}")
    assert response.status_code == 400
    errors = response.json()["errors"]
    assert [error["parameter"] for error in errors] == ["page_token"]
    assert page_token not in response.text


@pytest.mark.parametrize("task_logs", [None, []])
def test_list_tasks_none_stored(
    foca_client: Client,
    mongodb: MongoClient[dict[str, Any]],
    task_logs: list[Any] | None,
) -> None:
    """Runs without stored task logs (e.g., still running) have no tasks."""
    _insert(mongodb, wes_version="1.0")
    mongodb[RUN_DB][RUN_COLLECTION].update_one(
        {"run_log.run_id": RUN_ID}, {"$set": {"run_log.task_logs": task_logs}}
    )
    assert _tasks(foca_client).json() == {"task_logs": [], "next_page_token": ""}


def test_list_tasks_stored_invalid(
    foca_client: Client, mongodb: MongoClient[dict[str, Any]]
) -> None:
    """Stored task logs that don't conform to their model get `500`."""
    _insert(mongodb, wes_version="1.0")
    mongodb[RUN_DB][RUN_COLLECTION].update_one(
        {"run_log.run_id": RUN_ID}, {"$set": {"run_log.task_logs": "not a list"}}
    )
    response = _tasks(foca_client)
    assert response.status_code == 500
    assert response.json()["detail"] == "An unexpected error occurred."


@pytest.mark.parametrize("path", [f"/runs/{RUN_ID}/tasks", f"/runs/{RUN_ID}/tasks/t1"])
def test_tasks_of_unknown_run(foca_client: Client, path: str) -> None:
    """Tasks of unknown runs get `404`."""
    response = foca_client.get(f"{BASE_PATH}{path}")
    assert response.status_code == 404
    assert response.json()["detail"] == "The requested run wasn't found."


@pytest.mark.parametrize("path", [f"/runs/{RUN_ID}/tasks", f"/runs/{RUN_ID}/tasks/t1"])
def test_tasks_of_other_user(
    foca_client: Client,
    mongodb: MongoClient[dict[str, Any]],
    monkeypatch: pytest.MonkeyPatch,
    path: str,
) -> None:
    """Tasks of runs of other users get `403`, without asking the remote WES."""
    _insert(mongodb, owner="test|bob")
    _never_sent(monkeypatch)
    assert foca_client.get(f"{BASE_PATH}{path}").status_code == 403


def test_get_task_remote(
    foca_client: Client,
    mongodb: MongoClient[dict[str, Any]],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Tasks of runs at WES 1.1 are read there; identifiers are one segment."""
    _insert(mongodb)
    task = {**TASK_LOGS[1], "id": "a b%?"}
    requests = _answer(monkeypatch, 200, task)
    response = foca_client.get(f"{BASE_PATH}/runs/{RUN_ID}/tasks/a%20b%25%3F")
    assert response.status_code == 200
    assert response.json() == task
    assert requests == [("GET", f"/runs/{REMOTE_SEGMENT}/tasks/a%20b%25%3F")]


def test_get_task_remote_other_task(
    foca_client: Client,
    mongodb: MongoClient[dict[str, Any]],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A task of another identifier than asked for is an invalid response."""
    _insert(mongodb)
    _answer(monkeypatch, 200, TASK_LOGS[1])
    response = foca_client.get(f"{BASE_PATH}/runs/{RUN_ID}/tasks/t1")
    assert response.json() == INVALID_RESPONSE


@pytest.mark.parametrize("remote_run_id", [".", ".."])
def test_tasks_dot_segment_remote_run(
    foca_client: Client,
    mongodb: MongoClient[dict[str, Any]],
    monkeypatch: pytest.MonkeyPatch,
    remote_run_id: str,
) -> None:
    """Remote runs `.` and `..` are never asked: the stored task logs answer.

    As path segments, they would address other resources at the WES
    instance.
    """
    _insert(
        mongodb,
        wes_endpoint={
            "host": BACKEND_URL,
            "base_path": "/ga4gh/wes/v1",
            "run_id": remote_run_id,
            "wes_version": "1.1",
        },
    )
    _never_sent(monkeypatch)
    assert _tasks(foca_client).json()["task_logs"] == STORED_TASKS
    response = foca_client.get(f"{BASE_PATH}/runs/{RUN_ID}/tasks/t1")
    assert response.json() == STORED_TASKS[0]


@pytest.mark.parametrize("body", [{"name": "no identifier"}, ["no", "object"]])
def test_get_task_remote_invalid(
    foca_client: Client,
    mongodb: MongoClient[dict[str, Any]],
    monkeypatch: pytest.MonkeyPatch,
    body: Any,
) -> None:
    """Successful responses that are no task get `500`."""
    _insert(mongodb)
    _answer(monkeypatch, 200, body)
    response = foca_client.get(f"{BASE_PATH}/runs/{RUN_ID}/tasks/t1")
    assert response.json() == INVALID_RESPONSE


@pytest.mark.parametrize(
    ("status", "expected"),
    [
        (400, {**PASSED_ON[400], "status": 400}),
        (401, CREDENTIALS_REFUSED),
        (403, CREDENTIALS_REFUSED),
        (500, REMOTE_REFUSED),
    ],
)
def test_get_task_remote_error(
    foca_client: Client,
    mongodb: MongoClient[dict[str, Any]],
    monkeypatch: pytest.MonkeyPatch,
    status: int,
    expected: dict[str, Any],
) -> None:
    """Errors of the remote WES are handled as for task lists."""
    _insert(mongodb)
    _answer(monkeypatch, status, {"msg": "refused", "status_code": status})
    response = foca_client.get(f"{BASE_PATH}/runs/{RUN_ID}/tasks/t1")
    assert response.json() == expected


@pytest.mark.parametrize(
    ("task_id", "expected"), [("t1", STORED_TASKS[0]), ("pos-2", STORED_TASKS[2])]
)
def test_get_task_stored(
    foca_client: Client,
    mongodb: MongoClient[dict[str, Any]],
    monkeypatch: pytest.MonkeyPatch,
    task_id: str,
    expected: dict[str, Any],
) -> None:
    """Tasks of runs whose WES instance doesn't know them are the stored ones."""
    _insert(mongodb)
    requests = _answer(monkeypatch, 404, {"msg": "not found", "status_code": 404})
    response = foca_client.get(f"{BASE_PATH}/runs/{RUN_ID}/tasks/{task_id}")
    assert response.status_code == 200
    assert response.json() == expected
    assert len(requests) == 1


def test_get_task_stored_wes_1_0(
    foca_client: Client,
    mongodb: MongoClient[dict[str, Any]],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Tasks of runs at WES 1.0 are the stored ones, unsent."""
    _insert(mongodb, wes_version="1.0")
    _never_sent(monkeypatch)
    response = foca_client.get(f"{BASE_PATH}/runs/{RUN_ID}/tasks/pos-1")
    assert response.json() == STORED_TASKS[1]


def _stored_ids(
    foca_client: Client, mongodb: MongoClient[dict[str, Any]], task_logs: list[Any]
) -> list[str]:
    """Store task logs with a run at WES 1.0 and list the identifiers of its tasks.

    Args:
        foca_client: Test client of the app.
        mongodb: Database of the test.
        task_logs: Task logs to store.

    Returns:
        Identifiers of the tasks, in order.
    """
    _insert(mongodb, wes_version="1.0")
    mongodb[RUN_DB][RUN_COLLECTION].update_one(
        {"run_log.run_id": RUN_ID}, {"$set": {"run_log.task_logs": task_logs}}
    )
    response = _tasks(foca_client, "page_size=100")
    assert response.status_code == 200
    return [task["id"] for task in response.json()["task_logs"]]


@pytest.mark.parametrize(
    ("task_logs", "expected"),
    [
        ([{"name": "a"}, {"cmd": ["b"]}], ["0", "1"]),
        ([{"id": "1"}, {"name": "b"}], ["1", "pos-1"]),
        ([{"id": 1, "name": "a"}, {"id": "0", "name": "b"}], ["pos-0", "0"]),
        ([{"id": "pos-1", "name": "a"}, {"name": "b"}], ["pos-1", "pos-1-1"]),
    ],
    ids=["no identifiers", "identifier without name", "integer", "taken"],
)
def test_stored_task_ids_unique(
    foca_client: Client,
    mongodb: MongoClient[dict[str, Any]],
    task_logs: list[Any],
    expected: list[str],
) -> None:
    """Positions given as identifiers never equal the identifiers of other tasks.

    Without any (string) identifier, positions are the identifiers (as of
    WES 1.0); otherwise logs without one get their position with prefix
    `pos-`, and a suffix if a task has that identifier already.
    """
    assert _stored_ids(foca_client, mongodb, task_logs) == expected


@pytest.mark.parametrize("wes_version", ["1.0", "1.1"])
def test_get_task_not_found(
    foca_client: Client,
    mongodb: MongoClient[dict[str, Any]],
    monkeypatch: pytest.MonkeyPatch,
    wes_version: str,
) -> None:
    """Tasks that neither the WES instance nor the stored task logs have: `404`."""
    _insert(mongodb, wes_version=wes_version)
    _answer(monkeypatch, 404, {"msg": "not found", "status_code": 404})
    response = foca_client.get(f"{BASE_PATH}/runs/{RUN_ID}/tasks/t9")
    assert response.status_code == 404
    assert response.json() == TASK_NOT_FOUND


@pytest.mark.parametrize("task_id", [".", ".."])
def test_get_task_dot_segment_not_sent(
    foca_app: Any,
    mongodb: MongoClient[dict[str, Any]],
    monkeypatch: pytest.MonkeyPatch,
    task_id: str,
) -> None:
    """Dot segments, which address other resources, are never sent."""
    _insert(mongodb)
    _never_sent(monkeypatch)
    with foca_app.app.app_context(), pytest.raises(TaskNotFound):
        WorkflowRuns().get_task(run_id=RUN_ID, task_id=task_id, user_id=OWNER)


@pytest.mark.parametrize("task_id", [".", ".."])
def test_client_get_task_dot_segment(
    foca_app: Any, monkeypatch: pytest.MonkeyPatch, task_id: str
) -> None:
    """The WES client refuses dot segments as task identifiers."""
    _never_sent(monkeypatch)
    with foca_app.app.app_context(), pytest.raises(ValueError, match="dot segment"):
        WesClient(host=BACKEND_URL).get_task(run_id="R", task_id=task_id)


def _run_log_client(
    add_overlay: Callable[[str], None], token: str, public_url: bool
) -> TokenClient:
    """Create the app, with or without public URL, and a client of it.

    Args:
        add_overlay: Function merging further config over the test overlay.
        token: Access token of the client.
        public_url: Whether the app has a public URL (`PUBLIC_URL`, with the
            path prefix `/prowes`).

    Returns:
        Client of the app.
    """
    if public_url:
        add_overlay(f"server:\n  public_url: {PUBLIC_URL}/prowes\n")
    return TokenClient(init_app(), token)


@pytest.mark.parametrize(
    "wes_endpoint",
    [
        {"host": BACKEND_URL, "run_id": "R", "wes_version": "1.1"},
        {"host": BACKEND_URL, "run_id": "R", "wes_version": "1.0"},
        {"host": BACKEND_URL, "run_id": "R"},
        None,
    ],
    ids=["WES 1.1", "WES 1.0", "unknown version", "no WES endpoint"],
)
def test_run_log_task_logs_url(
    add_overlay: Callable[[str], None],
    token: str,
    mongodb: MongoClient[dict[str, Any]],
    wes_endpoint: dict[str, Any] | None,
) -> None:
    """Run logs get the URL of their tasks at proWES, whatever their WES.

    proWES serves the tasks of every run (at the WES instance, or from the
    stored task logs); stored URLs (e.g., of the WES instance) are never
    returned.
    """
    client = _run_log_client(add_overlay, token, public_url=True)
    _insert(mongodb, wes_endpoint=wes_endpoint)
    mongodb[RUN_DB][RUN_COLLECTION].update_one(
        {"run_log.run_id": RUN_ID},
        {"$set": {"run_log.task_logs_url": "https://wes.example.org/tasks"}},
    )
    with client:
        response = client.get(f"{BASE_PATH}/runs/{RUN_ID}")
    assert response.status_code == 200
    assert response.json()["task_logs_url"] == (
        f"{PUBLIC_URL}/prowes{BASE_PATH}/runs/{RUN_ID}/tasks"
    )
    assert response.json()["task_logs"] == [*STORED_TASK_LOGS[:2], {"cmd": ["echo"]}]


def test_run_log_without_task_logs_url(
    add_overlay: Callable[[str], None],
    token: str,
    mongodb: MongoClient[dict[str, Any]],
) -> None:
    """Without a public URL, run logs get no task list URL.

    Stored ones (e.g., of the WES instance) are never returned.
    """
    client = _run_log_client(add_overlay, token, public_url=False)
    _insert(mongodb)
    mongodb[RUN_DB][RUN_COLLECTION].update_one(
        {"run_log.run_id": RUN_ID},
        {"$set": {"run_log.task_logs_url": "https://wes.example.org/tasks"}},
    )
    with client:
        response = client.get(f"{BASE_PATH}/runs/{RUN_ID}")
    assert response.status_code == 200
    assert "task_logs_url" not in response.json()
