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
"""

from foca import get_config, get_custom_config
from foca.plugins import Backend
from foca.plugins.backends import BackendList

from pro_wes.config_models import (
    DEFAULT_API_PATH,
    WES_API,
    CustomConfig,
    WesServiceEntry,
)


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
    """Check the backend list, on startup.

    Must be called in an app context. Reads no registry.

    Raises:
        ValueError: The list has registry entries, but proWES has no public
            URL (`server.public_url`), so a registry that lists proWES itself
            couldn't be told apart (as FOCA's gateways require it); or a
            configured WES instance, or its WES API (`url` and `api_path`),
            is at or below the public URL, so that runs would be forwarded
            to proWES itself.
    """
    backend_list = get_backend_list()
    public_url = backend_list.public_url
    if public_url is None:
        if backend_list.has_registries():
            raise ValueError(
                "Backend lists with registry entries need the public URL of"
                " proWES (`server.public_url`)"
            )
        return
    for entry in backend_list.entries:
        if not isinstance(entry, WesServiceEntry):
            continue
        for url in (entry.url, f"{entry.url}{entry.api_path}"):
            # `expand()` leaves out backends at or below the public URL: the
            # same test as for each run, so that the two can't diverge
            probe = WesServiceEntry(
                type="ga4gh-wes", url=url, url_schemes=entry.url_schemes
            )
            if not BackendList([probe], api=WES_API, public_url=public_url).expand():
                raise ValueError(
                    f"WES instance {entry.id!r} is at or below the public URL"
                    " of proWES (`server.public_url`)"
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
