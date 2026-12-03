"""Tests of the credentials of WES instances (`auth`, #182).

proWES authenticates at WES instances with credentials of its own, as `auth`
of their entries says (`client_credentials`, `basic`, `none`; discovered
ones: that of their registry entry), looked up for each request
(`pro_wes.ga4gh.wes.backends`, `pro_wes.ga4gh.wes.client_wes`), and checked on
startup. Tokens come from a fake token provider; the client's requests go to
a fake guarded HTTP client.
"""

import base64
from collections.abc import Callable
from typing import Any

from foca.plugins.backends import ClientCredentialsConfig, CredentialsError, credentials
import pytest

from pro_wes.app import init_app
from pro_wes.exceptions import EngineRequestNotSent
from pro_wes.ga4gh.wes import backends, client_wes
from pro_wes.ga4gh.wes.client_wes import NO_CREDENTIALS, WesClient
from pro_wes.ga4gh.wes.routing import read_service_info
from tests.conftest import BACKEND_URL
from tests.ga4gh.wes.test_client_wes import (
    DISCOVERED_URL,
    REGISTRY_URL,
    SERVICE_INFO,
    FakeHttp,
    _registry,
)

TOKEN_ENDPOINT = "https://idp.example.org/token"  # noqa: S105 (a URL)
CLIENT_ID = "prowes"
CLIENT_SECRET = "client-secret"  # noqa: S105 (a fake secret, no credential)
OWN_TOKEN = "own-token"  # noqa: S105 (a fake token, no credential)
SECOND_URL = "https://second.example.org"


@pytest.fixture
def client_env(monkeypatch: pytest.MonkeyPatch) -> None:
    """Set the client ID and secret of proWES.

    Args:
        monkeypatch: Monkeypatch fixture of the test.
    """
    monkeypatch.setenv(backends.CLIENT_ID_ENV, CLIENT_ID)
    monkeypatch.setenv(backends.CLIENT_SECRET_ENV, CLIENT_SECRET)


@pytest.fixture
def tokens(monkeypatch: pytest.MonkeyPatch) -> list[tuple[Any, str | None]]:
    """Fake the token provider of proWES, recording its calls.

    Args:
        monkeypatch: Monkeypatch fixture of the test.

    Returns:
        The client settings and audience of each token request, in order;
        each gets `OWN_TOKEN`, with the audience appended if there is one.
    """
    calls: list[tuple[Any, str | None]] = []

    def _get_token(client: ClientCredentialsConfig, audience: str | None = None) -> str:
        """Record a token request, and answer it.

        Args:
            client: Client of proWES at its identity provider.
            audience: Audience of the token, if any.

        Returns:
            The token.
        """
        calls.append((client, audience))
        return OWN_TOKEN if audience is None else f"{OWN_TOKEN}-{audience}"

    monkeypatch.setattr(backends.token_provider, "get_token", _get_token)
    return calls


def _overlay(entries: str, client: str = "") -> str:
    """Get a config overlay with backend entries and proWES's client.

    Args:
        entries: Entries of `custom.wes.backends`, as YAML.
        client: Fields of `custom.wes.client_credentials`, as YAML (indented
            by six spaces), besides its token endpoint.

    Returns:
        The overlay.
    """
    return (
        "custom:\n  wes:\n    client_credentials:\n"
        f"      token_endpoint: {TOKEN_ENDPOINT}\n{client}"
        f"    backends:\n{entries}"
    )


def _entry(url: str = BACKEND_URL, extra: str = "") -> str:
    """Get a backend entry of a WES instance, of WES 1.1, as YAML.

    Args:
        url: URL of the WES instance.
        extra: Further fields, as YAML (indented by eight spaces).

    Returns:
        The entry.
    """
    return (
        f"      - type: ga4gh-wes\n        url: {url}\n"
        f'        labels: {{wes.version: "1.1"}}\n{extra}'
    )


def _send(url: str = BACKEND_URL, requests: int = 1) -> FakeHttp:
    """Send reads of a run to a WES instance with a fake guarded client.

    Must be called in an app context.

    Args:
        url: URL of the WES instance.
        requests: Number of requests.

    Returns:
        The fake guarded client, with the requests.
    """
    http = FakeHttp(body={"run_id": "RUN001", "state": "RUNNING"})
    client = WesClient(host=url)
    client.http = http  # type: ignore[assignment]
    for _ in range(requests):
        client.get_run_status(run_id="RUN001")
    return http


@pytest.mark.usefixtures("client_env")
def test_client_credentials(
    add_overlay: Callable[[str], None], tokens: list[tuple[Any, str | None]]
) -> None:
    """WES instances get proWES's token by default, fresh for each request."""
    add_overlay(_overlay(_entry()))
    app = init_app()
    with app.app.app_context():
        http = _send(requests=2)
    assert [call["headers"]["Authorization"] for call in http.calls] == [
        f"Bearer {OWN_TOKEN}"
    ] * 2
    assert len(tokens) == 2
    assert tokens[0][0].token_endpoint == TOKEN_ENDPOINT
    assert tokens[0][1] is None


@pytest.mark.usefixtures("client_env")
def test_client_credentials_audiences(
    add_overlay: Callable[[str], None], tokens: list[tuple[Any, str | None]]
) -> None:
    """With `audience_parameter`, each WES instance gets a token of its own.

    The audience is that of the entry, or else the URL of the WES instance.
    """
    add_overlay(
        _overlay(
            _entry(extra="        audience: wes-one\n") + _entry(url=SECOND_URL),
            client="      audience_parameter: audience\n",
        )
    )
    app = init_app()
    with app.app.app_context():
        first = _send()
        second = _send(url=SECOND_URL)
    assert first.calls[0]["headers"]["Authorization"] == f"Bearer {OWN_TOKEN}-wes-one"
    assert (
        second.calls[0]["headers"]["Authorization"]
        == f"Bearer {OWN_TOKEN}-{SECOND_URL}"
    )
    assert [audience for _, audience in tokens] == ["wes-one", SECOND_URL]


def test_basic(
    add_overlay: Callable[[str], None], monkeypatch: pytest.MonkeyPatch
) -> None:
    """WES instances with `auth: basic` get the HTTP Basic credentials named."""
    monkeypatch.setenv("WES_USER", "user")
    monkeypatch.setenv("WES_PASSWORD", "password")
    add_overlay(
        _overlay(
            _entry(
                extra="        auth: basic\n        basic:\n"
                "          username_env: WES_USER\n"
                "          password_env: WES_PASSWORD\n"
            )
        )
    )
    app = init_app()
    with app.app.app_context():
        http = _send()
    expected = base64.b64encode(b"user:password").decode()
    assert http.calls[0]["headers"]["Authorization"] == f"Basic {expected}"


def test_none(add_overlay: Callable[[str], None]) -> None:
    """WES instances with `auth: none` get no credentials."""
    add_overlay(_overlay(_entry(extra="        auth: none\n")))
    app = init_app()
    with app.app.app_context():
        http = _send()
    assert "Authorization" not in http.calls[0]["headers"]


@pytest.mark.usefixtures("client_env")
def test_discovered(
    add_overlay: Callable[[str], None],
    monkeypatch: pytest.MonkeyPatch,
    tokens: list[tuple[Any, str | None]],
) -> None:
    """Discovered WES instances get the credentials of their registry entry."""
    _registry(monkeypatch)
    add_overlay(
        "server:\n  public_url: https://prowes.example.org\n"
        + _overlay(
            "      - type: ga4gh-service-registry\n"
            f"        url: {REGISTRY_URL}\n"
            "        allow_private_addresses: true\n"
        )
    )
    app = init_app()
    with app.app.app_context():
        http = _send(url=DISCOVERED_URL)
    assert http.calls[0]["headers"]["Authorization"] == f"Bearer {OWN_TOKEN}"
    assert len(tokens) == 1


@pytest.mark.usefixtures("client_env", "tokens")
def test_removed_not_sent(
    add_overlay: Callable[[str], None], monkeypatch: pytest.MonkeyPatch
) -> None:
    """WES instances removed from the list get no further requests.

    Also from clients created before (e.g., of the worker, for long runs).
    """
    add_overlay(_overlay(_entry()))
    app = init_app()
    with app.app.app_context():
        http = _send()
        client = WesClient(host=BACKEND_URL)
        client.http = http  # type: ignore[assignment]
        monkeypatch.setattr(client_wes, "find_backend", lambda _host: None)
        with pytest.raises(EngineRequestNotSent) as info:
            client.get_run_status(run_id="RUN001")
    assert info.value.reason == NO_CREDENTIALS
    assert len(http.calls) == 1


def test_discovered_none(
    add_overlay: Callable[[str], None], monkeypatch: pytest.MonkeyPatch
) -> None:
    """Discovered WES instances of registry entries with `auth: none` get none."""
    _registry(monkeypatch)
    add_overlay(
        "server:\n  public_url: https://prowes.example.org\n"
        "custom:\n  wes:\n    backends:\n"
        "      - type: ga4gh-service-registry\n"
        f"        url: {REGISTRY_URL}\n"
        "        auth: none\n"
        "        allow_private_addresses: true\n"
    )
    app = init_app()
    with app.app.app_context():
        http = _send(url=DISCOVERED_URL)
    assert "Authorization" not in http.calls[0]["headers"]


@pytest.mark.usefixtures("foca_app")
def test_unlisted_not_sent() -> None:
    """Requests to WES instances that the list doesn't yield are not sent."""
    with pytest.raises(EngineRequestNotSent) as info:
        _send(url="https://unknown.example.org")
    assert info.value.reason == NO_CREDENTIALS


@pytest.mark.usefixtures("client_env")
def test_credentials_unavailable(
    add_overlay: Callable[[str], None], monkeypatch: pytest.MonkeyPatch
) -> None:
    """Requests without available credentials are not sent, nor tried again."""
    add_overlay(_overlay(_entry()))
    calls: list[str | None] = []

    def _get_token(
        _client: ClientCredentialsConfig, audience: str | None = None
    ) -> str:
        """Fail a token request.

        Args:
            _client: Client of proWES at its identity provider.
            audience: Audience of the token, if any.

        Raises:
            CredentialsError: Always.
        """
        calls.append(audience)
        raise CredentialsError(f"No token from {TOKEN_ENDPOINT}")

    monkeypatch.setattr(backends.token_provider, "get_token", _get_token)
    app = init_app()
    with app.app.app_context(), pytest.raises(EngineRequestNotSent) as info:
        _send()
    assert info.value.reason == NO_CREDENTIALS
    assert TOKEN_ENDPOINT in str(info.value)
    assert calls == [None]


@pytest.mark.usefixtures("client_env")
def test_service_info_without_credentials(
    add_overlay: Callable[[str], None],
    monkeypatch: pytest.MonkeyPatch,
    tokens: list[tuple[Any, str | None]],
) -> None:
    """Service infos, read to choose WES instances, are read without credentials."""
    add_overlay(_overlay(_entry()))
    http = FakeHttp(body=SERVICE_INFO)
    monkeypatch.setattr(
        "pro_wes.ga4gh.wes.client_wes.GuardedClient", lambda **_kwargs: http
    )
    app = init_app()
    with app.app.app_context():
        backend = backends.get_backend_list().expand()[0]
        assert read_service_info(backend)[0] == 200
    assert "Authorization" not in http.calls[0]["headers"]
    assert tokens == []


@pytest.mark.parametrize(
    ("entries", "unset", "missing"),
    [
        pytest.param(_entry(), backends.CLIENT_ID_ENV, "PROWES_CLIENT_ID", id="id"),
        pytest.param(
            _entry(), backends.CLIENT_SECRET_ENV, "PROWES_CLIENT_SECRET", id="secret"
        ),
        pytest.param(
            _entry(
                extra="        auth: basic\n        basic:\n"
                "          username_env: WES_USER\n"
                "          password_env: WES_PASSWORD\n"
            ),
            None,
            "WES_PASSWORD, WES_USER",
            id="basic",
        ),
    ],
)
@pytest.mark.usefixtures("client_env")
def test_startup_missing_env(
    add_overlay: Callable[[str], None],
    monkeypatch: pytest.MonkeyPatch,
    entries: str,
    unset: str | None,
    missing: str,
) -> None:
    """ProWES refuses to start without the credentials that it needs."""
    if unset is not None:
        monkeypatch.delenv(unset)
    add_overlay(_overlay(entries))
    with pytest.raises(RuntimeError, match=f"set the environment variables {missing}"):
        init_app()


def test_startup_client_without_provider(add_overlay: Callable[[str], None]) -> None:
    """`auth: client_credentials` needs the identity provider of proWES."""
    add_overlay(f"custom:\n  wes:\n    backends:\n{_entry()}")
    with pytest.raises(ValueError, match="does not match model") as info:
        init_app()
    assert " of `client_credentials`" in str(info.value.__cause__)


def test_startup_warnings(
    add_overlay: Callable[[str], None], monkeypatch: pytest.MonkeyPatch
) -> None:
    """WES instances without tokens, or with `http`, are warned about.

    The warnings are read from FOCA's logger, whose handlers FOCA's logging
    configuration replaces.
    """
    warnings: list[str] = []
    monkeypatch.setattr(
        credentials.logger,
        "warning",
        lambda message, *args: warnings.append(message % args),
    )
    monkeypatch.setenv("WES_USER", "user")
    monkeypatch.setenv("WES_PASSWORD", "password")
    add_overlay(
        _overlay(
            _entry(
                extra="        auth: basic\n        basic:\n"
                "          username_env: WES_USER\n"
                "          password_env: WES_PASSWORD\n"
            )
            + _entry(
                url="http://plain.example.org",
                extra="        auth: none\n        url_schemes: [http]\n",
            )
        )
    )
    init_app()
    assert any("auth: basic" in message for message in warnings)
    assert any("auth: none" in message for message in warnings)
    assert any("scheme 'http'" in message for message in warnings)


@pytest.mark.parametrize("audience_parameter", [None, "audience"])
@pytest.mark.usefixtures("client_env")
def test_startup_warns_shared_token(
    add_overlay: Callable[[str], None],
    monkeypatch: pytest.MonkeyPatch,
    audience_parameter: str | None,
) -> None:
    """Discovered WES instances that would share proWES's token are warned about.

    Args:
        add_overlay: Fixture that adds a config overlay.
        monkeypatch: Monkeypatch fixture of the test.
        audience_parameter: Audience parameter of proWES's client, if any.
    """
    warnings: list[str] = []
    monkeypatch.setattr(
        backends.logger,
        "warning",
        lambda message, *args: warnings.append(message % args),
    )
    client = (
        ""
        if audience_parameter is None
        else f"      audience_parameter: {audience_parameter}\n"
    )
    add_overlay(
        "server:\n  public_url: https://prowes.example.org\n"
        + _overlay(
            f"      - type: ga4gh-service-registry\n        url: {REGISTRY_URL}\n",
            client=client,
        )
    )
    init_app()
    shared = [message for message in warnings if "same token" in message]
    assert len(shared) == (1 if audience_parameter is None else 0)
