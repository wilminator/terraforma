"""Who is asking: the login in the session cookie, and the CSRF token.

Logging in puts the account id, its session version and a fresh CSRF
token in the signed session cookie, and hands the token to the page.
Every call that changes something sends it back in the X-CSRF-Token
header; another site can make the browser send the cookie, but it can't
read the token. A login only counts while its session version matches the
account's: bumping that (a password reset does) ends every login at once.

WebSockets carry no such header, so the fight socket checks the Origin
instead: only pages from this site may open one.
"""

import hmac
import secrets
from collections.abc import MutableMapping
from typing import Any

from fastapi import HTTPException, Request, status
from itsdangerous import SignatureExpired, TimestampSigner
from starlette.middleware.sessions import SessionMiddleware
from starlette.requests import HTTPConnection

# How far ahead of the server's clock a signature may be dated and still count. A clock that
# steps back (a virtual machine's, or one being corrected) makes a login made a moment ago look
# like it is from the future, and itsdangerous refuses that: the player would be logged out for
# no reason. A few seconds of leeway costs nothing, since a signature this young is not old.
CLOCK_LEEWAY = 10


class _LenientSigner(TimestampSigner):
    def unsign(self, signed_value, max_age=None, return_timestamp=False):
        try:
            return super().unsign(signed_value, max_age=max_age, return_timestamp=return_timestamp)
        except SignatureExpired as error:
            signed_at = error.date_signed
            if signed_at is None or int(signed_at.timestamp()) - self.get_timestamp() > CLOCK_LEEWAY:
                raise
            # Dated slightly ahead of this clock: the signature itself was checked, so accept it.
            return super().unsign(signed_value, max_age=None, return_timestamp=return_timestamp)


class TolerantSessionMiddleware(SessionMiddleware):
    """The session cookie middleware, forgiving a clock that stepped back by a few seconds (CLOCK_LEEWAY)."""

    def __init__(self, app, secret_key, *args, **kwargs):
        super().__init__(app, secret_key, *args, **kwargs)
        self.signer = _LenientSigner(str(secret_key))

SESSION_ACCOUNT = "account_id"
SESSION_VERSION = "version"
SESSION_CSRF = "csrf"
CSRF_HEADER = "X-CSRF-Token"


SUSPENDED = "Please sign in again."


def refuse_if_suspended(account) -> None:
    """403 for an account the sign-in provider has suspended: no login by any method until it is reinstated (``Account.suspended_by``)."""
    if account.is_blocked():
        raise HTTPException(status.HTTP_403_FORBIDDEN, SUSPENDED)


def start_session(request: Request, account_id: int, version: int) -> str:
    request.session.clear()
    request.session[SESSION_ACCOUNT] = account_id
    request.session[SESSION_VERSION] = version
    token = secrets.token_urlsafe(32)
    request.session[SESSION_CSRF] = token
    return token


def csrf_matches(request: Request) -> bool:
    expected = request.session.get(SESSION_CSRF, "")
    sent = request.headers.get(CSRF_HEADER, "")
    return bool(expected) and hmac.compare_digest(expected, sent)


def same_origin(connection: HTTPConnection) -> bool:
    """Whether the Origin header (which a WebSocket handshake and a browser's POST both carry) names this site. No header: no."""
    origin = connection.headers.get("origin")
    if origin is None:
        return False
    host = connection.headers.get("host", "")
    return origin.split("://", 1)[-1] == host


class ProxyHopsMiddleware:
    """Takes the caller's address from the proxy in front of the game, trusting exactly ``hops`` proxies and no more.

    Each proxy appends the address it saw to ``X-Forwarded-For`` (or, like Caddy with ``header_up X-Forwarded-For {client_ip}``,
    replaces the header with the one address it vouches for). Anything a player writes into the header comes first, so only the
    entries from the right can be trusted: with ``hops`` proxies in front, the caller is the ``hops``-th entry from the right.
    ``X-Forwarded-Proto`` is read the same way. With ``hops`` at 0 nothing is trusted and the address is the connection's own.
    A header with fewer entries than ``hops`` is not what the proxies would have sent, so it is ignored.
    """

    def __init__(self, app, hops: int):
        self.app, self.hops = app, hops

    async def __call__(self, scope: MutableMapping[str, Any], receive, send) -> None:
        if self.hops > 0 and scope["type"] in {"http", "websocket"}:
            headers = {name: value for name, value in scope["headers"]}
            forwarded = self._entry(headers.get(b"x-forwarded-for"))
            if forwarded:
                scope["client"] = (forwarded, 0)
            proto = self._entry(headers.get(b"x-forwarded-proto"))
            if proto in {"http", "https"}:
                scope["scheme"] = proto if scope["type"] == "http" else {"http": "ws", "https": "wss"}[proto]
        await self.app(scope, receive, send)

    def _entry(self, header: bytes | None) -> str | None:
        """The ``hops``-th entry from the right of a comma-separated header, or None when it has fewer."""
        if not header:
            return None
        entries = [entry.strip() for entry in header.decode("latin-1").split(",")]
        return entries[-self.hops] or None if len(entries) >= self.hops else None
