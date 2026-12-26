"""WES client, sending requests with FOCA's guarded HTTP client.

Requests to WES instances go through FOCA's guarded HTTP client
(:py:class:`foca.utils.http.GuardedClient`):

- `https` only, unless the configured entry of the WES instance allows
  `http` (`url_schemes`); TLS certificates are always verified, with the
  public certificate authorities, or with those of the file or directory
  that the environment variable `REQUESTS_CA_BUNDLE` names
  (:py:data:`CA_BUNDLE_ENV`) instead;
- configured WES instances may have private addresses (operators trust
  them); discovered ones only public ones, unless their registry entry has
  `allow_private_addresses`;
- each request carries the credentials of the WES instance's entry
  (`auth`), looked up for each try (cf.
  :py:func:`pro_wes.ga4gh.wes.backends.backend_credentials`), never those of
  proWES's caller; requests to WES instances that the backend list doesn't
  yield (e.g., of runs stored before it changed) are not sent, as proWES
  has no credentials for them; reads of the service info, which routing
  needs before it chooses a WES instance, carry none;
- redirects are not followed: they fail the request;
- each request ends within its timeout as a whole (name resolution,
  connecting, sending and reading), and responses are read up to
  `custom.wes.max_response_size` bytes;
- proxy settings and `.netrc` files of the environment are ignored.

Failed requests raise :py:class:`pro_wes.exceptions.EngineUnavailable`:
:py:class:`pro_wes.exceptions.EngineRequestNotSent` if the WES instance
certainly didn't get the request, and
:py:class:`pro_wes.exceptions.EngineOutcomeUnknown` if it may have got (and
processed) it, e.g., after a read timeout, or after a redirect or a
response that is no JSON.

Requests are tried again as `custom.wes.retry` says
(:py:class:`pro_wes.config_models.Retry`), after a wait that doubles with
each try, as long as another try may succeed and can't make the WES instance
do anything twice:

- requests that the WES instance certainly didn't get
  (:py:class:`pro_wes.exceptions.EngineRequestNotSent`), whatever their
  method, unless another try can't change that (`NOT_RETRIED_REASONS`, e.g.,
  hosts without allowed addresses, or no credentials);
- reads (`SAFE_METHODS`) also after read timeouts and lost connections, and
  after answers of the statuses of `RETRIED_STATUSES` (e.g., `503`); the
  answer of the last try is returned.

Requests that change something (`POST`) are never tried again once the WES
instance may have got them: e.g., after a read timeout, a lost connection or
any answer, also `502`, `503` and `504`, which gateways in front of WES
instances send also after the WES instance got the request.
"""

from collections.abc import Sequence
import logging
import os
import time
from typing import Any
from urllib.parse import quote, urlencode

from foca import get_custom_config
from foca.plugins import Backend
from foca.plugins.backends import (
    Credentials,
    CredentialsError,
    RegistryEntry,
    ServiceEntry,
)
from foca.utils.http import (
    GuardedClient,
    HttpResponse,
    RequestMaybeSent,
    RequestNotSent,
    ResponseTooLarge,
)
from pydantic import BaseModel, TypeAdapter, ValidationError
from urllib3 import encode_multipart_formdata

from pro_wes.config_models import CustomConfig, Retry, Timeout
from pro_wes.exceptions import (
    EngineOutcomeUnknown,
    EngineRequestNotSent,
    EngineUnavailable,
)
from pro_wes.ga4gh.wes.backends import backend_credentials, find_backend
from pro_wes.ga4gh.wes.models import (
    ErrorResponse,
    RunId,
    RunListResponse,
    RunRequest,
    RunStatus,
    ServiceInfo,
    TaskListResponse,
    TaskLog,
)

logger = logging.getLogger(__name__)

CA_BUNDLE_ENV = "REQUESTS_CA_BUNDLE"
"""Environment variable with the path of the certificate authorities that
WES instances are verified with, instead of the public ones (a file or a
directory, as for requests)."""

_TIMEOUT: TypeAdapter[float] = TypeAdapter(Timeout)

SAFE_METHODS = frozenset({"GET", "HEAD", "OPTIONS"})
"""Methods of requests that change nothing (RFC 9110, section 9.2.1), which
are tried again also if the WES instance may have got them."""

RETRIED_STATUSES = frozenset({502, 503, 504})
"""Statuses of answers to reads after which they are tried again."""

RETRIED_MAYBE_SENT = frozenset({"read_timeout", "connection_lost"})
"""Reasons of failed reads that the WES instance may have got after which
they are tried again (not, e.g., `response_too_large` or `redirect`, which
another try wouldn't change)."""

NO_CREDENTIALS = "no_credentials"
"""Reason of requests not sent as proWES has no credentials for the WES
instance (it isn't in the backend list, or its credentials are not
available, e.g., no token was obtained)."""

NOT_RETRIED_REASONS = frozenset(
    {"not_public", "invalid_url", "invalid_request", "invalid_header", NO_CREDENTIALS}
)
"""Reasons of requests not sent that another try wouldn't change (the host
has no allowed address, the URL or the request is invalid, or proWES has no
credentials for the WES instance: FOCA caches failed token requests for a few
seconds)."""

DOT_SEGMENTS = frozenset({".", ".."})
"""Path segments that address other resources than they name (RFC 3986,
section 5.2.4), which percent-encoding leaves as they are."""

_sleep = time.sleep
"""Function that waits between two tries (replaced in tests)."""


def _retried(method: str, error: EngineRequestNotSent | EngineOutcomeUnknown) -> bool:
    """Tell whether a failed request may be tried again.

    Args:
        method: HTTP method of the request.
        error: Error of the request.

    Returns:
        Whether another try may succeed and can't make the WES instance do
        anything twice: for requests that the WES instance certainly didn't
        get, unless their reason is one of `NOT_RETRIED_REASONS`; for reads
        (`SAFE_METHODS`) also after the reasons of `RETRIED_MAYBE_SENT`.
    """
    if isinstance(error, EngineRequestNotSent):
        return error.reason not in NOT_RETRIED_REASONS
    return method in SAFE_METHODS and error.reason in RETRIED_MAYBE_SENT


def _retried_status(method: str, status: int) -> bool:
    """Tell whether a request answered with a status may be tried again.

    Args:
        method: HTTP method of the request.
        status: Status of the answer.

    Returns:
        Whether the request is a read (`SAFE_METHODS`) and the status one of
        `RETRIED_STATUSES`.
    """
    return method in SAFE_METHODS and status in RETRIED_STATUSES


def _access(
    found: tuple[Backend, ServiceEntry | RegistryEntry] | None,
) -> tuple[bool, bool]:
    """Get what requests to a WES instance may do.

    Args:
        found: The WES instance and its entry in the backend list (cf.
            :py:func:`pro_wes.ga4gh.wes.backends.find_backend`), if it is
            listed.

    Returns:
        Whether `http` and whether private addresses are allowed: for
        configured WES instances, `http` if their entry allows it
        (`url_schemes`), and private addresses always; for discovered ones,
        `https` only, and private addresses if their registry entry allows
        them; for others (e.g., no longer listed), neither.
    """
    if found is None:
        return False, False
    _, entry = found
    if isinstance(entry, RegistryEntry):
        return False, entry.allow_private_addresses
    return "http" in entry.url_schemes, True


class WesClient:
    """Client to communicate with GA4GH WES API.

    Must be created in an app context (it reads the config and the backend
    list, cf. :py:mod:`pro_wes.ga4gh.wes.client_wes`). A client is not meant
    to be shared between threads.

    Arguments:
        host: Host at which the WES API is served; note that this should
            include the path information but *not* the base path path defined
            in the WES API specification; e.g., specify https://my.wes.com/api
            if the actual API is hosted at https://my.wes.com/api/ga4gh/wes/v1.
        base_path: Override the default path suffix defined in the WES API
            specification.
        retry: Retries of the requests; by default those of the config
            (`custom.wes.retry`).
        authenticate: Whether requests carry the credentials of the WES
            instance (cf. :py:mod:`pro_wes.ga4gh.wes.client_wes`); without,
            they carry none.

    Attributes:
        url: URL to WES endpoints, built from `url` and `base_path`,
            e.g.,"https://wes.rahtiapp.fi/ga4gh/wes/v1".
        host: Base URL of the WES instance.
        authenticate: Whether requests carry the credentials of the WES
            instance.
        timeout: Timeout of requests without one of their own, in seconds
            (`custom.defaults.timeout`).
        retry: Retries of the requests.
        http: Guarded HTTP client of the requests.
    """

    def __init__(
        self,
        host: str,
        base_path: str = "/ga4gh/wes/v1",
        retry: Retry | None = None,
        authenticate: bool = True,
    ) -> None:
        """Class constructor."""
        # without the separator for an empty base path (the API at `host`)
        self.url = "/".join(
            part for part in (host.rstrip("/"), base_path.strip("/")) if part
        )
        self.host = host
        self.authenticate = authenticate
        config = get_custom_config(CustomConfig)
        self.timeout: float = config.defaults.timeout
        self.retry: Retry = config.wes.retry if retry is None else retry
        self._found = find_backend(host)
        allow_http, allow_private_addresses = _access(self._found)
        self.http = GuardedClient(
            ca_bundle=os.environ.get(CA_BUNDLE_ENV) or None,
            timeout=self.timeout,
            allow_http=allow_http,
            allow_private_addresses=allow_private_addresses,
            max_response_size=config.wes.max_response_size,
        )

    def get_service_info(
        self,
        timeout: float | None = None,
    ) -> ErrorResponse | ServiceInfo:
        """Retrieve information about the WES instance.

        Validated against WES 1.1.0 (`ServiceInfo`): the service info of WES
        1.0.x instances (e.g., `workflow_engine_versions` as strings) is
        invalid; their versions are read with :py:meth:`read_service_info`.

        Args:
            timeout: Timeout of the request as a whole, in seconds; by
                default the client's (`custom.defaults.timeout`).

        Returns:
            Response object according to WES API schema `ServiceInfo`, or an
            error (cf. `_read()`). Cf.
                `pro_wes/api/20230914.tag_1_1_0.workflow_execution_service.openapi.yaml`

        Raises:
            pro_wes.exceptions.EngineUnavailable: The request failed, or a
                response of `2xx` status is no JSON.
            ValueError: A response of `2xx` status is no `ServiceInfo`.
        """
        return self._read("/service-info", ServiceInfo, timeout)

    def read_service_info(self, timeout: float | None = None) -> tuple[int, Any]:
        """Read the service info of the WES instance, as it is.

        Not validated, as WES instances of other WES versions serve other
        forms (cf. :py:mod:`pro_wes.ga4gh.wes.routing`).

        Args:
            timeout: Timeout of the request as a whole, in seconds; by
                default the client's (`custom.defaults.timeout`).

        Returns:
            Status of the response (any but a redirect), and its parsed JSON
            body (`None` if it is no JSON).

        Raises:
            pro_wes.exceptions.EngineUnavailable: The request failed.
        """
        response = self._send("GET", "/service-info", timeout=timeout)
        try:
            body = response.json()
        except ValueError:
            body = None
        return response.status, body

    def post_run(
        self,
        form_data: dict[str, str],
        attachments: Sequence[tuple[str, bytes]] | None = None,
        timeout: float | None = None,
        deadline: float | None = None,
    ) -> ErrorResponse | RunId:
        """Send workflow run request.

        The run request is sent as `multipart/form-data`, as the WES API
        specifies.

        Args:
            form_data: Form data according to WES API schema `RunRequest`. Cf.
                `pro_wes/api/20230914.tag_1_1_0.workflow_execution_service.openapi.yaml`
                The following form fields are required:
                * `workflow_params`
                * `workflow_type`
                * `workflow_type_version`
                * `workflow_url`
                The following form fields are optional:
                * `tags`
                * `workflow_engine_parameters`
                * `workflow_engine` and `workflow_engine_version` (WES
                  1.1.0; left out for WES 1.0)
            attachments: Workflow attachments: file name and contents of
                each, sent as parts `workflow_attachment`, in order.
            timeout: Timeout of the request as a whole, in seconds; by
                default the client's (`custom.defaults.timeout`).
            deadline: `time.monotonic()` value after which the request is
                not tried again, if any (the first try is always made).

        Returns:
            WES API schema `RunId` if the WES instance accepted the run (a
            `2xx` status), else `ErrorResponse` with the HTTP status of the
            response, whatever its body (e.g., problem details, or no JSON).
            Cf.
                `pro_wes/api/20230914.tag_1_1_0.workflow_execution_service.openapi.yaml`

        Raises:
            pro_wes.exceptions.EngineUnavailable: The request failed, or a
                response of `2xx` status is no JSON.
            ValueError: The form data does not conform to the expected schema
                (nothing is sent), or a response of `2xx` status is no
                `RunId`, or one with an identifier that can't address the run
                (cf. `is_usable()`).
        """
        try:
            RunRequest(**form_data)
        except Exception as exc:
            # the form data aren't logged (e.g., workflow parameters)
            raise ValueError(f"invalid form data: {type(exc).__name__}") from None
        fields: list[tuple[str, str | tuple[str, bytes]]] = list(form_data.items())
        fields.extend(
            ("workflow_attachment", attachment) for attachment in attachments or ()
        )
        data, content_type = encode_multipart_formdata(fields)
        response = self._send(
            "POST",
            "/runs",
            timeout=timeout,
            data=data,
            content_type=content_type,
            deadline=deadline,
        )
        answer = _parse(response, RunId)
        if isinstance(answer, RunId) and not is_usable(answer.run_id):
            raise ValueError(
                f"invalid response: unusable run identifier (status {response.status})"
            )
        return answer

    def get_runs(
        self,
        timeout: float | None = None,
    ) -> ErrorResponse | RunListResponse:
        """Retrieve list of workflow runs.

        Args:
            timeout: Timeout of the request as a whole, in seconds; by
                default the client's (`custom.defaults.timeout`).

        Returns:
            WES API schema `RunListResponse`, or an error (cf. `_read()`). Cf.
                `pro_wes/api/20230914.tag_1_1_0.workflow_execution_service.openapi.yaml`

        Raises:
            pro_wes.exceptions.EngineUnavailable: The request failed, or a
                response of `2xx` status is no JSON.
            ValueError: A response of `2xx` status is no `RunListResponse`.
        """
        return self._read("/runs", RunListResponse, timeout)

    def get_run(
        self,
        run_id: str,
        timeout: float | None = None,
    ) -> dict[str, Any]:
        """Retrieve detailed information about a workflow run.

        The response is not validated against the WES API schema `RunLog`
        (workaround for cwl-WES, whose responses don't conform to it).

        Args:
            run_id: Workflow run identifier.
            timeout: Timeout of the request as a whole, in seconds; by
                default the client's (`custom.defaults.timeout`).

        Returns:
            Response object, as sent; according to WES API schema `RunLog` if
                the service conforms to it. Cf.
                `pro_wes/api/20230914.tag_1_1_0.workflow_execution_service.openapi.yaml`

        Raises:
            pro_wes.exceptions.EngineUnavailable: The request failed, or the
                response is of an error status or no JSON object.
        """
        response = self._send("GET", _run_path(run_id), timeout=timeout)
        if not _is_success(response):
            raise EngineUnavailable(
                f"external workflow engine answered with status {response.status}"
            )
        body = _json(response)
        if not isinstance(body, dict):
            raise EngineUnavailable("external workflow engine sent no JSON object")
        return body

    def get_run_status(
        self,
        run_id: str,
        timeout: float | None = None,
    ) -> ErrorResponse | RunStatus:
        """Retrieve status information about a workflow run.

        Args:
            run_id: Workflow run identifier.
            timeout: Timeout of the request as a whole, in seconds; by
                default the client's (`custom.defaults.timeout`).

        Returns:
            WES API schema `RunStatus`, or an error (cf. `_read()`). Cf.
                `pro_wes/api/20230914.tag_1_1_0.workflow_execution_service.openapi.yaml`

        Raises:
            pro_wes.exceptions.EngineUnavailable: The request failed, or a
                response of `2xx` status is no JSON.
            ValueError: A response of `2xx` status is no `RunStatus`.
        """
        return self._read(f"{_run_path(run_id)}/status", RunStatus, timeout)

    def cancel_run(
        self,
        run_id: str,
        timeout: float | None = None,
    ) -> ErrorResponse | RunId:
        """Cancel workflow run.

        Args:
            run_id: Workflow run identifier.
            timeout: Timeout of the request as a whole, in seconds; by
                default the client's (`custom.defaults.timeout`).

        Returns:
            WES API schema `RunId` if the WES instance accepted the
            cancellation (a `2xx` status), else `ErrorResponse` with the
            HTTP status of the response, whatever its body (e.g., problem
            details, or no JSON). Cf.
                `pro_wes/api/20230914.tag_1_1_0.workflow_execution_service.openapi.yaml`

        Raises:
            pro_wes.exceptions.EngineUnavailable: The request failed, or a
                response of `2xx` status is no JSON.
            ValueError: A response of `2xx` status is no `RunId`.
        """
        return _parse(
            self._send("POST", f"{_run_path(run_id)}/cancel", timeout=timeout), RunId
        )

    def list_tasks(
        self,
        run_id: str,
        page_size: int,
        page_token: str = "",
        timeout: float | None = None,
    ) -> ErrorResponse | TaskListResponse:
        """Retrieve a page of the tasks of a workflow run (WES 1.1.0).

        Args:
            run_id: Workflow run identifier at the WES instance.
            page_size: Number of tasks of the page, at most.
            page_token: Token of the page, as the WES instance issued it;
                none (empty) for the first page.
            timeout: Timeout of the request as a whole, in seconds; by
                default the client's (`custom.defaults.timeout`).

        Returns:
            WES API schema `TaskListResponse` if the WES instance answered
            with a `2xx` status, else `ErrorResponse` with the HTTP status of
            the response, whatever its body. Cf.
                `pro_wes/api/20230914.tag_1_1_0.workflow_execution_service.openapi.yaml`

        Raises:
            pro_wes.exceptions.EngineUnavailable: The request failed, or a
                response of `2xx` status is no JSON.
            ValueError: A response of `2xx` status is no `TaskListResponse`.
        """
        query: dict[str, str | int] = {"page_size": page_size}
        if page_token:
            query["page_token"] = page_token
        path = f"{_run_path(run_id)}/tasks?{urlencode(query)}"
        return self._read(path, TaskListResponse, timeout)

    def get_task(
        self,
        run_id: str,
        task_id: str,
        timeout: float | None = None,
    ) -> ErrorResponse | TaskLog:
        """Retrieve a task of a workflow run (WES 1.1.0).

        Args:
            run_id: Workflow run identifier at the WES instance.
            task_id: Task identifier.
            timeout: Timeout of the request as a whole, in seconds; by
                default the client's (`custom.defaults.timeout`).

        Returns:
            WES API schema `TaskLog` if the WES instance answered with a
            `2xx` status, else `ErrorResponse` with the HTTP status of the
            response, whatever its body. Cf.
                `pro_wes/api/20230914.tag_1_1_0.workflow_execution_service.openapi.yaml`

        Raises:
            pro_wes.exceptions.EngineUnavailable: The request failed, or a
                response of `2xx` status is no JSON.
            ValueError: A response of `2xx` status is no `TaskLog`, or the
                task identifier is a dot segment (`.` or `..`), which would
                address another resource (nothing is sent).
        """
        if task_id in DOT_SEGMENTS:
            raise ValueError("task identifier is a dot segment")
        path = f"{_run_path(run_id)}/tasks/{_segment(task_id)}"
        return self._read(path, TaskLog, timeout)

    def _read[T: BaseModel](
        self, path: str, model: type[T], timeout: float | None
    ) -> ErrorResponse | T:
        """Read a resource of the WES API, as a model or an error.

        Args:
            path: Path of the resource, relative to the WES API, with query.
            model: Model of successful responses.
            timeout: Timeout of the request as a whole, in seconds.

        Returns:
            The body of a `2xx` response as the model, else `ErrorResponse`
            with the HTTP status of the response, whatever its body.

        Raises:
            pro_wes.exceptions.EngineUnavailable: The request failed, or a
                response of `2xx` status is no JSON.
            ValueError: A response of `2xx` status is no JSON object of the
                model.
        """
        return _parse(self._send("GET", path, timeout=timeout), model)

    def require_listed(self) -> tuple[Backend, ServiceEntry | RegistryEntry]:
        """Get the backend and entry of the WES instance in the backend list.

        Looked up again for each call, so that requests of long-lived
        clients (e.g., of the worker) follow changes of the list: a WES
        instance that it no longer yields gets no request, and one whose
        entry changed gets the credentials of the new entry.

        Returns:
            The backend and the entry that yields it.

        Raises:
            pro_wes.exceptions.EngineRequestNotSent: The backend list doesn't
                yield the WES instance, so proWES has no credentials for it
                (reason `no_credentials`).
        """
        self._found = find_backend(self.host)
        if self._found is None:
            raise EngineRequestNotSent(
                f"WES instance {self.host} is not in the backend list"
                " (`custom.wes.backends`): no credentials",
                reason=NO_CREDENTIALS,
            )
        return self._found

    def headers(
        self,
        content_type: str | None = None,
    ) -> dict[str, str]:
        """Get the headers of a request.

        Each request gets its own headers, with credentials looked up for it
        (fresh tokens for long-lived clients, e.g., of the worker), so that
        none sticks to later requests. Without credentials (`auth: none`, or
        `authenticate` off), no `Authorization` header is sent.

        Args:
            content_type: Type of content sent with the request, if any.

        Returns:
            Headers: `Accept` (JSON), and `Content-Type` and `Authorization`
            if given.

        Raises:
            pro_wes.exceptions.EngineRequestNotSent: proWES has no
                credentials for the WES instance (reason `no_credentials`):
                the backend list doesn't yield it, or its credentials are
                not available (e.g., no token was obtained); nothing is
                sent.
        """
        headers = {"Accept": "application/json"}
        if content_type is not None:
            headers["Content-Type"] = content_type
        if self.authenticate:
            self._credentials().apply(headers)
        return headers

    def _credentials(self) -> Credentials:
        """Get the credentials of a request to the WES instance.

        Returns:
            The credentials of its entry.

        Raises:
            pro_wes.exceptions.EngineRequestNotSent: proWES has no
                credentials for the WES instance (reason `no_credentials`).
        """
        found = self.require_listed()
        try:
            return backend_credentials(*found)
        except CredentialsError as exc:
            # FOCA's messages name variables and endpoints, never secrets
            raise EngineRequestNotSent(
                f"No credentials for WES instance {self.host}: {exc}",
                reason=NO_CREDENTIALS,
            ) from exc

    def _send(
        self,
        method: str,
        path: str,
        timeout: float | None = None,
        data: bytes | None = None,
        content_type: str | None = None,
        deadline: float | None = None,
    ) -> HttpResponse:
        """Send a request to the WES API, and try again as `retry` says.

        Each try has the timeout of its own. Failed tries are tried again if
        another try may succeed and can't make the WES instance do anything
        twice (cf. :py:mod:`pro_wes.ga4gh.wes.client_wes`), up to
        `retry.attempts` tries, unless the wait before the next try would end
        after the deadline.

        Args:
            method: HTTP method.
            path: Path of the endpoint, relative to the WES API.
            timeout: Timeout of each try as a whole, in seconds; by default
                the client's.
            data: Body, if any.
            content_type: Type of the body, if any.
            deadline: `time.monotonic()` value after which no try starts,
                if any (the first try is always made).

        Returns:
            Response of the last try, of any status but a redirect.

        Raises:
            pro_wes.exceptions.EngineRequestNotSent: The WES instance
                certainly didn't get the last try (cf. `_send_once()`).
            pro_wes.exceptions.EngineOutcomeUnknown: The WES instance may
                have got the last try (cf. `_send_once()`).
            pydantic.ValidationError: The timeout is invalid (cf.
                `_send_once()`).
        """
        attempt = 1
        while True:
            try:
                response = self._send_once(method, path, timeout, data, content_type)
            except (EngineRequestNotSent, EngineOutcomeUnknown) as exc:
                if not (
                    _retried(method, exc)
                    and self._wait(attempt, deadline, method, path, exc.reason)
                ):
                    raise
            else:
                if not (
                    _retried_status(method, response.status)
                    and self._wait(
                        attempt, deadline, method, path, f"status {response.status}"
                    )
                ):
                    return response
            attempt += 1

    def _wait(
        self,
        attempt: int,
        deadline: float | None,
        method: str,
        path: str,
        cause: str,
    ) -> bool:
        """Wait before the next try of a request, if there is one.

        Args:
            attempt: Number of the try that failed (from 1).
            deadline: `time.monotonic()` value after which no try starts,
                if any.
            method: HTTP method of the request, for the log.
            path: Path of the request, for the log.
            cause: Why the try failed, for the log.

        Returns:
            Whether there is a next try: tries are left (`retry.attempts`),
            and the wait (`retry.backoff`, doubled for each further try, up
            to `retry.max_backoff`) ended before the deadline (checked
            before and after it).
        """
        if attempt >= self.retry.attempts:
            return False
        wait = min(self.retry.backoff * 2 ** (attempt - 1), self.retry.max_backoff)
        if deadline is not None and time.monotonic() + wait >= deadline:
            return False
        logger.warning(
            "%s %s%s failed (%s); trying again in %s s (try %d of %d)",
            method,
            self.url,
            path,
            cause,
            wait,
            attempt + 1,
            self.retry.attempts,
        )
        _sleep(wait)
        # e.g., after a sleep that ended late
        return deadline is None or time.monotonic() < deadline

    def _send_once(
        self,
        method: str,
        path: str,
        timeout: float | None = None,
        data: bytes | None = None,
        content_type: str | None = None,
    ) -> HttpResponse:
        """Send a request to the WES API, once.

        Args:
            method: HTTP method.
            path: Path of the endpoint, relative to the WES API.
            timeout: Timeout of the request as a whole, in seconds; by
                default the client's.
            data: Body, if any.
            content_type: Type of the body, if any.

        Returns:
            Response, of any status but a redirect.

        Raises:
            pro_wes.exceptions.EngineRequestNotSent: The WES instance
                certainly didn't get the request (e.g., its host has no
                allowed address, connecting or the TLS handshake failed, the
                timeout passed before sending, or the CA bundle doesn't exist
                or holds no certificate).
            pro_wes.exceptions.EngineOutcomeUnknown: The WES instance may
                have got the request (e.g., the response timed out, or is
                larger than `custom.wes.max_response_size`, or a redirect).
            pydantic.ValidationError: The timeout is not positive, finite and
                at most `pro_wes.config_models.MAX_TIMEOUT` (a `ValueError`;
                nothing is sent).
        """
        url = f"{self.url}{path}"
        # FOCA's `request()` takes no timeout: set the client's per request
        # (clients aren't shared between threads), within the bounds of the
        # config, as larger ones overflow FOCA's deadlines
        self.http.timeout = _TIMEOUT.validate_python(
            self.timeout if timeout is None else timeout
        )
        try:
            response: HttpResponse = self.http.request(
                method, url, headers=self.headers(content_type), data=data
            )
        except ResponseTooLarge as exc:
            logger.error(
                "Response of WES instance larger than allowed"
                " (`custom.wes.max_response_size`): %s",
                exc,
            )
            raise EngineOutcomeUnknown(str(exc), reason=exc.reason) from exc
        except RequestMaybeSent as exc:
            raise EngineOutcomeUnknown(str(exc), reason=exc.reason) from exc
        except RequestNotSent as exc:
            raise EngineRequestNotSent(str(exc), reason=exc.reason) from exc
        # the WES instance (or a proxy in front of it) got the request and may
        # have processed it, but sent no usable answer
        if 300 <= response.status < 400:
            raise EngineOutcomeUnknown(
                f"{method} {url} redirected (status {response.status}); redirects"
                " are not followed",
                reason="redirect",
            )
        return response


def _segment(value: str) -> str:
    """Percent-encode a value as one segment of a path.

    Args:
        value: Value, e.g., an identifier.

    Returns:
        The value with all characters but unreserved ones percent-encoded,
        slashes included, so that it stays one segment.
    """
    return quote(value, safe="")


def is_usable(run_id: str) -> bool:
    """Tell whether an identifier can address a run of a WES instance.

    Args:
        run_id: Workflow run identifier at the WES instance.

    Returns:
        Whether it is a path segment of its own (not empty, nor a dot
        segment) and can be encoded (JSON allows lone surrogates, which UTF-8,
        and so the database, doesn't).
    """
    try:
        run_id.encode()
    except UnicodeEncodeError:
        return False
    return run_id != "" and run_id not in DOT_SEGMENTS


def _run_path(run_id: str) -> str:
    """Get the path of a run, relative to the WES API.

    WES instances choose the identifiers of their runs, so they are escaped,
    lest a WES instance points requests with the credentials of proWES at
    other resources of its host.

    Args:
        run_id: Workflow run identifier at the WES instance.

    Returns:
        The path, with the identifier as one segment.

    Raises:
        pro_wes.exceptions.EngineRequestNotSent: The identifier can't address
            a run (cf. `is_usable()`; e.g., stored by an earlier version);
            reason `invalid_request`.
    """
    if not is_usable(run_id):
        raise EngineRequestNotSent(
            "run identifier of the WES instance can't address a run",
            reason="invalid_request",
        )
    return f"/runs/{_segment(run_id)}"


def _is_success(response: HttpResponse) -> bool:
    """Tell whether a response has a `2xx` status.

    Args:
        response: Response of the WES instance.

    Returns:
        Whether its status is a `2xx` one.
    """
    return 200 <= response.status < 300


def _parse[T: BaseModel](response: HttpResponse, model: type[T]) -> ErrorResponse | T:
    """Parse a response as the model of an operation, or as an error.

    The HTTP status decides, as error responses have various bodies (WES
    `ErrorResponse`, problem details, or no JSON).

    Args:
        response: Response of the WES instance.
        model: Model of successful responses.

    Returns:
        The body of a `2xx` response as the model, else `ErrorResponse` with
        the HTTP status of the response, whatever its body.

    Raises:
        pro_wes.exceptions.EngineOutcomeUnknown: A response of `2xx` status is
            no JSON.
        ValueError: A response of `2xx` status is no JSON object of the
            model; the message holds nothing of the body, as it is logged.
    """
    if not _is_success(response):
        return ErrorResponse(
            msg=f"WES instance answered with status {response.status}",
            status_code=response.status,
        )
    body = _json(response)
    try:
        return model.model_validate(body)
    except ValidationError:
        raise ValueError(
            f"invalid response: no {model.__name__} (status {response.status},"
            f" {len(response.content)} bytes)"
        ) from None


def _json(response: HttpResponse) -> Any:
    """Parse the body of a response of a WES instance as JSON.

    Args:
        response: Response of the WES instance.

    Returns:
        Parsed body.

    Raises:
        pro_wes.exceptions.EngineOutcomeUnknown: The body is no JSON.
    """
    try:
        return response.json()
    except (RecursionError, ValueError) as exc:
        # also JSON too deeply nested to decode
        raise EngineOutcomeUnknown(
            "external workflow engine sent no JSON", reason="invalid_json"
        ) from exc
