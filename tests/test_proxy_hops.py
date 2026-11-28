"""The caller's address behind a proxy: trust exactly `trusted_proxy_hops` proxies, never what a player writes into the header."""

import asyncio

import pytest

from terraforma.api.security import ProxyHopsMiddleware
from terraforma.settings import SettingsError, load_settings

pytestmark = pytest.mark.accounts

PEER = ("10.0.0.5", 4000)


def call(hops: int, headers: dict[str, str], kind: str = "http") -> dict:
    """What the app behind the middleware sees of a request that came from PEER with these headers."""
    seen: dict = {}

    async def app(scope, receive, send):
        seen.update(scope)

    scope = {
        "type": kind,
        "client": PEER,
        "scheme": "http" if kind == "http" else "ws",
        "headers": [(name.lower().encode(), value.encode()) for name, value in headers.items()],
    }
    asyncio.run(ProxyHopsMiddleware(app, hops)(scope, None, None))
    return seen


def test_with_no_trusted_proxy_the_header_is_ignored():
    seen = call(0, {"X-Forwarded-For": "203.0.113.9", "X-Forwarded-Proto": "https"})
    assert seen["client"] == PEER
    assert seen["scheme"] == "http"


def test_one_proxy_that_replaced_the_header_gives_the_real_address():
    # Caddy's `header_up X-Forwarded-For {client_ip}`: one entry, the address the proxy vouches for.
    assert call(1, {"X-Forwarded-For": "203.0.113.9"})["client"] == ("203.0.113.9", 0)


def test_a_player_cannot_choose_their_address_by_writing_the_header():
    # The player sent "1.2.3.4"; the one trusted proxy appended the address it saw. Only the last entry counts.
    assert call(1, {"X-Forwarded-For": "1.2.3.4, 203.0.113.9"})["client"] == ("203.0.113.9", 0)
    assert call(1, {"X-Forwarded-For": " 1.2.3.4 ,  203.0.113.9 "})["client"] == ("203.0.113.9", 0)


def test_two_trusted_proxies_count_two_entries_from_the_right():
    assert call(2, {"X-Forwarded-For": "1.2.3.4, 203.0.113.9, 172.16.0.2"})["client"] == ("203.0.113.9", 0)


def test_a_header_with_fewer_entries_than_proxies_is_ignored():
    assert call(2, {"X-Forwarded-For": "203.0.113.9"})["client"] == PEER


def test_a_missing_or_empty_header_leaves_the_connections_own_address():
    assert call(1, {})["client"] == PEER
    assert call(1, {"X-Forwarded-For": ""})["client"] == PEER
    assert call(1, {"X-Forwarded-For": "203.0.113.9,"})["client"] == PEER, "an empty last entry is not an address"


def test_the_forwarded_scheme_is_read_the_same_way():
    assert call(1, {"X-Forwarded-Proto": "https"})["scheme"] == "https"
    assert call(1, {"X-Forwarded-Proto": "http, https"})["scheme"] == "https"
    assert call(1, {"X-Forwarded-Proto": "gopher"})["scheme"] == "http"
    assert call(1, {"X-Forwarded-Proto": "https"}, kind="websocket")["scheme"] == "wss"
    assert call(1, {"X-Forwarded-Proto": "http"}, kind="websocket")["scheme"] == "ws"


def test_other_scopes_pass_through():
    seen = {}

    async def app(scope, receive, send):
        seen.update(scope)

    asyncio.run(ProxyHopsMiddleware(app, 1)({"type": "lifespan"}, None, None))
    assert seen == {"type": "lifespan"}


def test_the_setting_defaults_to_trusting_no_proxy_and_is_range_checked(tmp_path):
    base = 'session_secret = "' + "x" * 40 + '"\n'
    path = tmp_path / "settings.toml"
    path.write_text(base)
    assert load_settings(path).trusted_proxy_hops == 0
    path.write_text(base + "trusted_proxy_hops = 1\n")
    assert load_settings(path).trusted_proxy_hops == 1
    for bad in ("-1", "6", '"one"'):
        path.write_text(base + f"trusted_proxy_hops = {bad}\n")
        with pytest.raises(SettingsError, match="trusted_proxy_hops"):
            load_settings(path)


def test_the_app_uses_the_setting(tmp_path):
    """create_app wires the middleware from the setting: a login attempt's rate limit sees the proxy's address, not the proxy itself."""
    from terraforma.app import create_app
    from terraforma.settings import Settings

    settings = Settings(session_secret="x" * 40, database_url=f"sqlite+aiosqlite:///{tmp_path}/t.db", trusted_proxy_hops=1)
    app = create_app(settings)
    names = [middleware.cls.__name__ for middleware in app.user_middleware]
    assert names[0] == "ProxyHopsMiddleware", "it must be outermost, so everything else sees the real address"
