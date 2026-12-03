"""WES backends of proWES: configured and discovered in service registries.

The backend list `custom.wes.backends` is a typed backend list of FOCA
(:py:class:`foca.plugins.backends.BackendList`, API `wes`), with entries for
WES instances (:py:class:`pro_wes.config_models.WesServiceEntry`) and service
registries (:py:class:`pro_wes.config_models.WesRegistryEntry`); expanding
them, discovery (`GET /services` and `GET /verifications` of each registry,
with FOCA's guarded HTTP client) and its caches are FOCA's.

New runs go to the first backend of the list that can run them, by its WES
version (:py:func:`pro_wes.ga4gh.wes.routing.select_backend`), until plugins
choose them (#121).

proWES authenticates at WES instances with credentials of its own, never
with those of its callers, as `auth` of their entry says (discovered WES
instances: that of their registry entry), with FOCA's credentials of backends
(:py:mod:`foca.plugins.backends.credentials`): `client_credentials`, an
access token of proWES from its identity provider
(`custom.wes.client_credentials`), with the client ID and secret of the
environment variables `PROWES_CLIENT_ID` and `PROWES_CLIENT_SECRET`;
`basic`, HTTP Basic credentials of the environment variables that the entry
names; or `none`. They are looked up for each request
(:py:func:`backend_credentials`), so that the worker gets fresh tokens while
it tracks long runs.
"""

import logging

from foca import get_config, get_custom_config
from foca.plugins import Backend
from foca.plugins.backends import (
    BackendList,
    Credentials,
    RegistryEntry,
    ServiceEntry,
    TokenProvider,
    get_credentials,
)
from foca.plugins.backends import check_backends as check_backend_list

from pro_wes.config_models import (
    DEFAULT_API_PATH,
    WES_API,
    CustomConfig,
    WesServiceEntry,
)

logger = logging.getLogger(__name__)

CLIENT_ID_ENV = "PROWES_CLIENT_ID"
"""Environment variable with the client ID of proWES at its identity
provider (`auth: client_credentials`)."""

CLIENT_SECRET_ENV = "PROWES_CLIENT_SECRET"  # noqa: S105 (a variable name)
"""Environment variable with the client secret of proWES at its identity
provider (`auth: client_credentials`)."""

token_provider = TokenProvider(CLIENT_ID_ENV, CLIENT_SECRET_ENV)
"""Access tokens of proWES, cached per process (cf.
:py:class:`foca.plugins.backends.TokenProvider`)."""


def get_backend_list() -> BackendList:
    """Get the backend list of proWES.

    Must be called in an app context.

    Returns:
        The backends of `custom.wes.backends`, without those at or below the
        public URL of proWES (`server.public_url`).
    """
    return BackendList(
        get_custom_config(CustomConfig).wes.backends,
        api=WES_API,
        public_url=get_config().server.public_url,
    )


def check_backends() -> None:
    """Check the backend list and its credentials, on startup.

    Must be called in an app context. Reads no registry, and fetches no
    token. Logs how WES instances are called, with warnings for those
    without tokens (`auth: basic` or `none`), for `http` (cf.
    :py:func:`foca.plugins.backends.check_backends`), and for registry
    entries whose WES instances would share proWES's token with all others
    (`auth: client_credentials` without `audience_parameter`).

    Raises:
        RuntimeError: The list has registry entries, but proWES has no public
            URL (`server.public_url`), so a registry that lists proWES itself
            couldn't be told apart; a configured WES instance, or its WES API
            (`url` and `api_path`), is at or below the public URL, so that
            runs would be forwarded to proWES itself; or environment
            variables with credentials are not set (`PROWES_CLIENT_ID` and
            `PROWES_CLIENT_SECRET` for `auth: client_credentials`, those of
            `basic` for `auth: basic`).
    """
    wes = get_custom_config(CustomConfig).wes
    public_url = get_config().server.public_url
    check_backend_list(
        wes.backends,
        client=wes.client_credentials,
        provider=token_provider,
        api=WES_API,
        public_url=public_url,
        key="custom.wes.backends",
    )
    shared = [
        entry.url
        for entry in wes.backends
        if isinstance(entry, RegistryEntry) and entry.auth == "client_credentials"
    ]
    if shared and wes.client_credentials.audience_parameter is None:
        logger.warning(
            "WES instances discovered at registries %s get the same token as"
            " all other WES instances, which they could replay there: set"
            " `custom.wes.client_credentials.audience_parameter` for a token"
            " per WES instance, if the identity provider supports it",
            ", ".join(shared),
        )
    if public_url is None:
        return
    for entry in wes.backends:
        if not isinstance(entry, WesServiceEntry):
            continue
        # `expand()` leaves out backends at or below the public URL: the same
        # test as for each run, so that the two can't diverge
        url = f"{entry.url}{entry.api_path or ''}"
        probe = WesServiceEntry(
            type="ga4gh-wes", url=url, url_schemes=entry.url_schemes, auth="none"
        )
        if not BackendList([probe], api=WES_API, public_url=public_url).expand():
            raise RuntimeError(
                f"The WES API of WES instance {entry.id!r} ({url}) is at or"
                " below the public URL of proWES (`server.public_url`)"
            )


def find_backend(
    host: str,
) -> tuple[Backend, ServiceEntry | RegistryEntry] | None:
    """Look up a WES instance in the backend list, by its base URL.

    Must be called in an app context. Hosts missing from the registry
    snapshot of the process are looked up again in the registries (at most
    once per registry every 10 seconds, FOCA's `MIN_REFRESH_INTERVAL`):
    another process (e.g., the app, for the Celery worker) may have chosen a
    WES instance that this process's snapshot doesn't list yet.

    Args:
        host: Base URL of the WES instance.

    Returns:
        The WES instance and its entry (the registry entry, for discovered
        ones); `None` if the list doesn't yield it (e.g., after it was
        removed from the config).
    """
    backend_list = get_backend_list()
    backend = backend_list.find(host)
    if backend is None:
        return None
    return backend, backend_list.entry_for(backend)


def backend_credentials(
    backend: Backend, entry: ServiceEntry | RegistryEntry
) -> Credentials:
    """Get the credentials of a request to a WES instance.

    Must be called in an app context, for each request (tokens are cached).

    Args:
        backend: The WES instance (cf. :py:func:`find_backend`).
        entry: Its entry.

    Returns:
        The credentials of its entry (`auth`), a `requests` auth object.

    Raises:
        foca.plugins.backends.CredentialsError: The credentials are not
            available (e.g., environment variables not set, or no token
            obtained from the identity provider).
    """
    return get_credentials(
        backend,
        entry,
        client=get_custom_config(CustomConfig).wes.client_credentials,
        provider=token_provider,
    )


def api_path(backend: Backend, backend_list: BackendList) -> str:
    """Get the path of the WES API of a backend.

    Args:
        backend: Candidate of the list.
        backend_list: List that it comes from.

    Returns:
        API path of its entry, for configured WES instances; that of the WES
        specification, for discovered ones (registries list the URLs of
        services with it, cf. `foca.plugins.backends.API_TYPES`).
    """
    entry = backend_list.entry_for(backend)
    if isinstance(entry, WesServiceEntry):
        # set when the entry is validated (`""` if the API is at `url`)
        return entry.api_path or ""
    return DEFAULT_API_PATH
