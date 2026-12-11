"""Custom app config models."""

from pathlib import Path
from typing import Annotated, Any, Literal, Self

from foca.plugins.backends import (
    API_TYPES,
    BackendList,
    ClientCredentialsConfig,
    RegistryEntry,
    ServiceEntry,
    check_client_credentials,
)
from foca.utils.http import MAX_RESPONSE_SIZE
from foca.utils.misc import generate_id
from pydantic import (
    BaseModel,
    ConfigDict,
    Field,
    NonNegativeInt,
    PositiveInt,
    field_validator,
    model_validator,
)

from pro_wes.ga4gh.wes.versions import SUPPORTED, WES_VERSION_LABEL, parse_supported

WES_API = "wes"
"""API of the backends (cf. `foca.plugins.backends.API_TYPES`)."""

DEFAULT_API_PATH = API_TYPES[WES_API].path
"""Path of the WES API, relative to the URL of a backend, as the WES
specification has it (`/ga4gh/wes/v1`); that of the API of proWES too."""

MAX_TIMEOUT = 86400
"""Maximum timeout of requests to WES instances, in seconds (a day); larger
values (and infinity) overflow the deadlines of FOCA's guarded client."""

Timeout = Annotated[float, Field(gt=0, le=MAX_TIMEOUT, allow_inf_nan=False)]
"""Timeout of requests to WES instances, in seconds: positive and finite."""


class WesServiceEntry(ServiceEntry):
    """WES instance of `custom.wes.backends` (`type: ga4gh-wes`).

    The backend entry of FOCA (:py:class:`foca.plugins.backends.ServiceEntry`),
    with its type, API path (by default that of the WES specification),
    credentials (`auth`: `client_credentials` by default, `basic` or `none`;
    cf. :py:mod:`foca.plugins.backends.credentials`) and their checks; the
    backend list (:py:class:`Wes`) refuses entries of other types (e.g.,
    `ga4gh-tes`).
    """


class WesRegistryEntry(RegistryEntry):
    """Service registry of `custom.wes.backends` (`type: ga4gh-service-registry`).

    The registry entry of FOCA (:py:class:`foca.plugins.backends.RegistryEntry`),
    whose verified WES instances are used, at the API path of the WES
    specification, with the credentials of the entry (`auth`:
    `client_credentials` by default, or `none`).
    """


WesBackendEntry = Annotated[
    WesServiceEntry | WesRegistryEntry, Field(discriminator="type")
]
"""Entry of `custom.wes.backends`."""


MAX_ATTEMPTS = 100
"""Maximum tries of a request to a WES instance."""

MAX_BACKOFF = 3600
"""Maximum wait between two tries of a request to a WES instance, in seconds
(an hour)."""

Backoff = Annotated[float, Field(ge=0, le=MAX_BACKOFF, allow_inf_nan=False)]
"""Wait between two tries of a request, in seconds: non-negative and finite."""


class Retry(BaseModel):
    """Retries of requests to WES instances (`custom.wes.retry`).

    Each request to a WES instance is tried up to `attempts` times, as long
    as it fails in a way that another try may change, and that can't make
    the WES instance do anything twice (cf.
    :py:mod:`pro_wes.ga4gh.wes.client_wes`): reads (`GET`) after errors of
    connections, timeouts and the statuses `502`, `503` and `504`; requests
    that change something (`POST`, e.g., new runs and cancellations) only if
    the WES instance certainly didn't get them (e.g., the connection was
    refused). Before the second try, proWES waits `backoff` seconds, and
    twice as long before each further one, but at most `max_backoff`
    seconds.

    Args:
        attempts: Tries of each request, from 1 (no retries) to 100.
        backoff: Seconds to wait before the second try (`0`: none).
        max_backoff: Longest wait between two tries, in seconds.

    Attributes:
        attempts: Tries of each request.
        backoff: Seconds to wait before the second try.
        max_backoff: Longest wait between two tries, in seconds.
    """

    model_config = ConfigDict(extra="forbid")

    attempts: Annotated[int, Field(ge=1, le=MAX_ATTEMPTS)] = 3
    backoff: Backoff = 1
    max_backoff: Backoff = 10


class Wes(BaseModel):
    """WES backend configuration.

    Args:
        backends: WES instances that runs may be forwarded to, in order:
            configured ones (`type: ga4gh-wes`) and service registries whose
            verified WES instances are used (`type: ga4gh-service-registry`;
            cf. :py:mod:`foca.plugins.backends`). None by default: runs are
            refused until a deployment configures them.
        max_response_size: Maximum size of each response of a WES instance,
            in bytes (by default FOCA's, 16 MiB); larger responses fail the
            request.
        version_cache_ttl: Seconds that the WES version of a WES instance,
            as read from its service info, is cached (cf.
            :py:mod:`pro_wes.ga4gh.wes.routing`).
        retry: Retries of requests to WES instances.
        client_credentials: Client of proWES at its identity provider, whose
            access tokens WES instances with `auth: client_credentials` get
            (cf. :py:class:`foca.plugins.backends.ClientCredentialsConfig`);
            its ID and secret come from the environment variables
            `PROWES_CLIENT_ID` and `PROWES_CLIENT_SECRET`.

    Attributes:
        backends: WES instances that runs may be forwarded to, in order.
        max_response_size: Maximum size of each response of a WES instance,
            in bytes.
        version_cache_ttl: Seconds that the WES version of a WES instance,
            as read from its service info, is cached.
        retry: Retries of requests to WES instances.
        client_credentials: Client of proWES at its identity provider.
    """

    model_config = ConfigDict(extra="forbid", hide_input_in_errors=True)

    backends: list[WesBackendEntry] = []
    max_response_size: PositiveInt = MAX_RESPONSE_SIZE
    version_cache_ttl: PositiveInt = 3600
    retry: Retry = Retry()
    client_credentials: ClientCredentialsConfig = ClientCredentialsConfig()

    @model_validator(mode="after")
    def known_versions(self) -> Self:
        """Refuse labels `wes.version` of versions that proWES doesn't support.

        Returns:
            The configuration.

        Raises:
            ValueError: The label of an entry is set to another version.
        """
        supported = ", ".join(f'"{version}"' for version in sorted(SUPPORTED))
        for entry in self.backends:
            label = entry.labels.get(WES_VERSION_LABEL)
            if label is not None and parse_supported(label) is None:
                raise ValueError(
                    f"Label `{WES_VERSION_LABEL}` of backend entry {entry.id}:"
                    f" {label!r} is none of the supported WES versions"
                    f" ({supported})"
                )
        return self

    @model_validator(mode="after")
    def valid_list(self) -> Self:
        """Check the entries as FOCA's backend lists of WES instances do.

        Returns:
            The configuration.

        Raises:
            ValueError: An entry of a backend has the type of another API
                (e.g., `ga4gh-tes`), or two entries have the same identifier
                (cf. :py:class:`foca.plugins.backends.BackendList`); or the
                entries don't fit the client of proWES (e.g., `auth:
                client_credentials` without an identity provider; cf.
                :py:func:`foca.plugins.backends.check_client_credentials`).
        """
        BackendList(self.backends, api=WES_API)
        check_client_credentials(self.backends, self.client_credentials)
        return self


class Defaults(BaseModel):
    """Model for global default parameters.

    Args:
        timeout: Timeout of requests to WES instances (e.g., status and
            cancellation), in seconds, for each request as a whole. May be
            overridden by more specific parameters for each endpoint.

    Attributes:
        timeout: Timeout of requests to WES instances, in seconds.
    """

    timeout: Timeout = 3


class PostRuns(BaseModel):
    """Model for controller config parameters for operation `POST /runs`.

    Attributes:
        storage_path: Location inside the app container where storage will be
            mounted.
        db_insert_attempts: How many times the controller will create new run
            identifiers for inserting a new run document in the database. If
            exceeded, a `500/InternalServerError` will be returned.
        id_charset: Characters of run identifiers, taken as is (expressions
            such as `string.digits` are not evaluated).
        id_length: Length of run identifiers.
        timeout_post: Timeout of sending a new workflow run request to a
            remote WES instance, and of reading run logs, in seconds, for
            each request as a whole.
        forward_timeout: Seconds for forwarding a new run as a whole: all
            tries at all WES instances that can run it (cf.
            `custom.wes.retry`). Runs go to the next WES instance only if the
            current one certainly didn't get them; no further try (or WES
            instance) starts once this time has passed, but the first try at
            the first WES instance always does.
        timeout_job: How long, in seconds, a background job tracking a
            workflow run is allowed to run. Set to `None` to disable timing
            out.
        polling_wait: How long, in seconds, the worker should wait in between
            status update calls.
        polling_attempts: How often the worker should attempt in a row to
            receive a valid run status response from the remote WES service
            until an error is raised and the job is set to state
            `SYSTEM_ERROR`. Once a valid response is obtained, the counter is
            reset to 1.
        max_attachments: Maximum number of workflow attachments of a run
            (`0` allows none); runs with more are rejected with `413 Content
            Too Large`.
        max_attachment_size: Maximum size of each workflow attachment, in
            bytes; runs with larger ones are rejected with `413 Content Too
            Large`. All attachments together are limited by the size of
            request bodies (`server.max_content_length`).
        max_tags_size: Maximum size of the tags of a run, in bytes: of their
            JSON text, as stored (UTF-8, after removing credentials in URLs,
            cf. `url_credentials`); runs with larger tags are rejected with
            `400 Bad Request`. Stored runs with larger tags (e.g., stored
            before the limit) are listed by `GET /runs` with empty tags. At
            least 2, the size of no tags (`{}`).
        url_credentials: What happens to runs with credentials in the URLs of
            their run requests (`https://user:password@host/...`, in
            `workflow_url` and in the strings of `workflow_params`,
            `workflow_engine_parameters` and `tags`; cf.
            `pro_wes.utils.urls.has_credentials`): they are rejected with
            `400 Bad Request` (`reject`), or the credentials are removed
            (`strip`), before runs are stored or forwarded.
    """

    storage_path: Path = Path("/data")
    db_insert_attempts: int = 10
    id_charset: str = "ABCDEFGHIJKLMNOPQRSTUVWXYZ0123456789"
    id_length: int = 6
    timeout_post: Timeout = 30
    forward_timeout: Timeout = 30
    timeout_job: int | None = None
    polling_wait: float = 3
    polling_attempts: int = 100
    max_attachments: NonNegativeInt = 100
    max_attachment_size: PositiveInt = 1048576
    max_tags_size: Annotated[int, Field(ge=2)] = 16384
    url_credentials: Literal["reject", "strip"] = "reject"

    @field_validator("id_charset")
    @classmethod
    def id_charset_valid(cls, value: str) -> str:
        """Ensure that the characters of run identifiers can be used.

        Args:
            value: Characters of run identifiers.

        Returns:
            The characters.

        Raises:
            ValueError: The characters are empty or an expression (e.g.,
                `string.digits`), which FOCA no longer evaluates.
        """
        try:
            generate_id(charset=value, length=1)
        except (TypeError, ValueError) as exc:
            raise ValueError(f"unusable characters of run identifiers: {exc}") from exc
        return value


MAX_QUERY_LIMIT = 2**62
"""Largest maximum page size of `GET /runs` (`max_page_size`): MongoDB takes
8-byte integers only as the limit of a query (the page size plus one)."""


class ListRuns(BaseModel):
    """Model for controller config parameters for operation `GET /runs`.

    Its bounds apply to `GET /runs/{run_id}/tasks`, too.

    Args:
        default_page_size: Number of runs per page of requests without
            `page_size`; 1 to `max_page_size`.
        max_page_size: Largest number of runs per page; requests with larger
            page sizes (or below 1) are refused with `400 Bad Request`, so
            that no request lists more runs at once.

    Attributes:
        default_page_size: Number of runs per page of requests without
            `page_size`.
        max_page_size: Largest number of runs per page.
    """

    default_page_size: PositiveInt = 5
    max_page_size: Annotated[int, Field(ge=1, le=MAX_QUERY_LIMIT)] = 100

    @model_validator(mode="after")
    def default_within_max(self) -> Self:
        """Check that the default page size is at most the maximum.

        Returns:
            The configuration.

        Raises:
            ValueError: The default page size is larger than the maximum.
        """
        if self.default_page_size > self.max_page_size:
            raise ValueError(
                f"default_page_size ({self.default_page_size}) must be at most"
                f" max_page_size ({self.max_page_size})"
            )
        return self


class CustomConfig(BaseModel):
    """Custom app configuration.

    Args:
        defaults: Global configuration parameters.
        post_runs: Configuration parameters for operation `POST /runs`.
        list_runs: Configuration parameters for operation `GET /runs`.
        wes: WES backends that runs are forwarded to.

    Attributes:
        defaults: Global configuration parameters.
        post_runs: Configuration parameters for operation `POST /runs`.
        list_runs: Configuration parameters for operation `GET /runs`.
        wes: WES backends that runs are forwarded to.
    """

    defaults: Defaults = Defaults()
    post_runs: PostRuns = PostRuns()
    list_runs: ListRuns = ListRuns()
    wes: Wes = Wes()

    @model_validator(mode="before")
    @classmethod
    def no_service_info(cls, data: Any) -> Any:
        """Refuse the service info of earlier versions (`custom.service_info`).

        Without this check, it would be ignored, and the service info of the
        configuration served instead.

        Args:
            data: Values of the section.

        Returns:
            The values, unchanged.

        Raises:
            ValueError: The section has key `service_info`.
        """
        if isinstance(data, dict) and "service_info" in data:
            raise ValueError(
                "`custom.service_info` moved to `service_info.service` "
                '(served by FOCA); cf. "Upgrading" in the documentation'
            )
        return data
