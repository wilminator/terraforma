"""Settings, read from a TOML file.

Everything comes from one file: ``settings.toml`` in the working directory,
or the file at the path in ``TERRAFORMA_SETTINGS``. The file holds secrets
(the session secret, the database password, mail and provider keys), so it is
meant to be delivered as a secrets file: mounted read-only into the container
(a bind mount or a Compose secret), owned by root, readable by the user the
game runs as, never in git. The engine only ever reads it, and never prints
anything that is in it: a problem is reported as what is wrong and where, with
no value (``SettingsError``), and the settings objects hide their values when
printed.

    database_url = "postgresql+asyncpg://terraforma:secret@db/terraforma"
    session_secret = "a long random string"
    secure_cookies = true
    key_dir = "keys"

    [mail]
    host = "smtp.example.com"
    username = "..."
    password = "..."
    from_address = "Vanguard Tavern <noreply@example.com>"

    [[external_providers]]
    name = "google"
    label = "Google"
    issuer = "https://accounts.google.com"
    client_id = "..."
    client_secret = "..."
"""

import os
import tomllib
from pathlib import Path
from typing import Literal
from urllib.parse import urlsplit

from pydantic import BaseModel, ConfigDict, Field, ValidationError, field_validator, model_validator

from .addons import ADDON_KEY


class SettingsError(Exception):
    """The settings file can't be used. The message says what is wrong and where, and never shows a value from the file."""


class Redacted(BaseModel):
    """A settings section whose values never appear when it is printed or logged (they include secrets)."""

    def __repr__(self) -> str:
        return f"{type(self).__name__}(...)"

    __str__ = __repr__


class MailSettings(Redacted):
    """Outgoing mail (Cloudflare: port 465, implicit TLS, an API key as username and password)."""

    model_config = ConfigDict(extra="forbid")

    host: str
    port: int = 465
    # TLS from the first byte (port 465), rather than STARTTLS (port 587).
    implicit_tls: bool = True
    username: str
    password: str
    from_address: str


LOCAL_HOSTS = {"localhost", "127.0.0.1", "[::1]"}


class OidcClient(Redacted):
    """A site allowed to sign players in with this game (see README, "The engine as a sign-in provider")."""

    model_config = ConfigDict(extra="forbid")

    client_id: str = Field(pattern=r"^[A-Za-z0-9_.-]{3,64}$")
    # What the site sends to the token call. At least 32 characters.
    client_secret: str = Field(min_length=32)
    # The addresses the player may be sent back to, compared exactly (no patterns, no prefixes).
    redirect_uris: list[str] = Field(min_length=1)
    # Only for the game maker's own notes in settings.toml.
    name: str = ""

    @field_validator("redirect_uris")
    @classmethod
    def _exact_addresses(cls, values: list[str]) -> list[str]:
        for value in values:
            try:
                parts = urlsplit(value)
                host = parts.hostname
            except ValueError as error:
                raise ValueError(f"{value!r} is not an address") from error
            if parts.scheme not in {"https", "http"} or not parts.netloc or not host or "@" in parts.netloc or parts.fragment:
                raise ValueError(f"{value!r} must be a full https:// address with no user name and no #fragment")
            if parts.scheme == "http" and (f"[{host}]" if ":" in host else host) not in LOCAL_HOSTS:
                raise ValueError(f"{value!r} must use https (plain http is for localhost only)")
        return values


def _web_address(value: str, setting: str) -> str:
    """$value if it is an https address (http only for this computer, for development)."""
    parts = urlsplit(value)
    local = parts.hostname in {"localhost", "127.0.0.1", "::1"}
    if parts.scheme != "https" and not (parts.scheme == "http" and local):
        raise ValueError(f"{setting} must be an https address (http is accepted only for localhost)")
    if not parts.hostname or parts.fragment:
        raise ValueError(f"{setting} is not a valid address")
    return value


class ExternalProvider(Redacted):
    """One provider players may sign in with. ``kind`` says how it talks:

    ``oidc`` (the default): any OpenID Connect provider (Google, Microsoft, ...). Needs ``issuer``, ``client_id`` and ``client_secret``.
    ``facebook``: Facebook Login (OAuth 2 code flow, then the Graph API). Needs ``client_id`` (the app id) and ``client_secret``.
    ``steam``: Steam (OpenID 2.0). Needs nothing else: Steam has no keys and gives no email address, so it can sign in or be
    linked to a player who already has an account, but not make one.

    The address to register at the provider as the redirect address is ``<public_url>/api/external/<name>/callback``.
    """

    model_config = ConfigDict(extra="forbid")

    # Appears in addresses and in the database: lowercase letters, digits, _ and -.
    name: str = Field(pattern=r"^[a-z0-9_-]{1,32}$")
    # What the sign-in button says.
    label: str = Field(min_length=1, max_length=64)
    kind: Literal["oidc", "facebook", "steam"] = "oidc"
    # The provider's issuer address; its settings are found at <issuer>/.well-known/openid-configuration. Only for kind "oidc".
    issuer: str = ""
    client_id: str = ""
    client_secret: str = ""
    # Only for kind "oidc" (default: openid and email; both are required). Facebook always asks for its "email" permission.
    scopes: list[str] = ["openid", "email"]
    # Both set: used instead of the provider's published settings (for a provider that publishes none). Only for kind "oidc".
    authorization_endpoint: str | None = None
    token_endpoint: str | None = None
    # Where the provider publishes the keys that sign its ID tokens and messages (found in its published settings when not given; must be
    # given when the endpoints above are). Only for kind "oidc".
    jwks_uri: str | None = None
    # The signature algorithms an ID token from this provider may use; its signature is always checked. Google and Microsoft sign with RS256;
    # the Wilminator Games account service signs with ES256 only, so its section says ["ES256"]. Only for kind "oidc".
    id_token_algorithms: list[Literal["ES256", "RS256"]] = Field(default=["ES256", "RS256"], min_length=1)
    # true: the provider may tell this site that a person deleted their account there (POST <public_url>/api/external/<name>/events,
    # a signed "account deleted" message). Off by default. Only for kind "oidc".
    deletion_events: bool = False
    # true: player-typed names (hero, team, alliance, handle) are sent to this provider's name check before they are saved, with the
    # client id and secret above (README, "Screening names"). Off by default; at most one provider. Only for kind "oidc".
    name_screen: bool = False
    # The name check's base address; <issuer>/api/names when left out. Must be https.
    name_api: str = ""

    @field_validator("issuer", "authorization_endpoint", "token_endpoint", "jwks_uri", "name_api")
    @classmethod
    def _is_a_web_address(cls, value: str | None, info) -> str | None:
        return value if value is None or value == "" else _web_address(value, info.field_name)

    @field_validator("scopes")
    @classmethod
    def _asks_for_openid_and_email(cls, value: list[str]) -> list[str]:
        if "openid" not in value or "email" not in value:
            raise ValueError('scopes must include "openid" and "email"')
        return value

    @model_validator(mode="after")
    def _fits_its_kind(self) -> "ExternalProvider":
        if self.kind == "oidc":
            for setting in ("issuer", "client_id", "client_secret"):
                if not getattr(self, setting):
                    raise ValueError(f"{setting} is needed")
            if (self.authorization_endpoint is None) != (self.token_endpoint is None):
                raise ValueError("authorization_endpoint and token_endpoint are set together or not at all")
            if self.authorization_endpoint and not self.jwks_uri:
                raise ValueError("endpoints given here need jwks_uri too: the ID token's signature is checked against the provider's keys")
            if self.name_api and not self.name_screen:
                raise ValueError("name_api is for name_screen = true")
            return self
        # Facebook and Steam have fixed addresses, so the settings that point elsewhere are mistakes, not options.
        for setting in ("issuer", "authorization_endpoint", "token_endpoint", "jwks_uri"):
            if getattr(self, setting):
                raise ValueError(f"{setting} is only for kind \"oidc\"")
        if self.scopes != ["openid", "email"]:
            raise ValueError('scopes is only for kind "oidc"')
        if self.id_token_algorithms != ["ES256", "RS256"]:
            raise ValueError('id_token_algorithms is only for kind "oidc"')
        if self.deletion_events:
            raise ValueError('deletion_events is only for kind "oidc"')
        if self.name_screen or self.name_api:
            raise ValueError('name_screen and name_api are only for kind "oidc"')
        if self.kind == "facebook" and not (self.client_id and self.client_secret):
            raise ValueError("client_id and client_secret are needed")
        if self.kind == "steam" and (self.client_id or self.client_secret):
            raise ValueError("steam has no client_id or client_secret")
        return self


class Settings(Redacted):
    # A misspelled setting is an error, not silently ignored.
    model_config = ConfigDict(extra="forbid")

    # SQLAlchemy async URL: postgresql+asyncpg://, mysql+aiomysql:// or
    # sqlite+aiosqlite:///path.db
    database_url: str = "sqlite+aiosqlite:///terraforma.db"
    # Signs the session cookie. At least 32 characters.
    session_secret: str = Field(min_length=32)
    # Send the session cookie over HTTPS only. Off only for local dev.
    secure_cookies: bool = True
    # How many proxies sit in front of the game and are trusted to say who is calling (X-Forwarded-For, X-Forwarded-Proto). 0: none, the
    # address is the connection's own (right for development). The NAS stacks set 1: Caddy replaces X-Forwarded-For with the real address.
    # Rate limits are by address, so a wrong number here either lumps every player together or lets a player pick their own address.
    trusted_proxy_hops: int = Field(default=0, ge=0, le=5)
    # How long a login lasts, in seconds.
    session_max_age: int = 60 * 60 * 24 * 14
    # The address players reach the game at, for links in emails.
    public_url: str = "http://localhost:8000"
    # Development without [mail]: messages are written here as .eml files.
    outbox_dir: Path = Path("outbox")
    # Where the encryption key files live (two slots: current and previous).
    key_dir: Path = Path("keys")
    # No [mail] section: the game sends no mail (fine for development).
    mail: MailSettings | None = None
    # How often the server looks for fights whose round time has run out, in seconds (0: never, for tests).
    fight_timer_seconds: float = Field(default=1.0, ge=0)
    # Several servers on one database: how often a server reads the fight pushes the others wrote, in seconds (0: one server, nothing
    # is written or read; a cluster sets about 0.5).
    fight_event_poll_seconds: float = Field(default=0.0, ge=0)
    # How often the server tidies up what has gone stale (housekeeping jobs), in seconds (0: never, for tests).
    housekeeping_seconds: float = Field(default=3600.0, ge=0)
    # How long a pending drop (need/want or hand-out) may wait for its players before housekeeping settles it with the
    # answers so far, in seconds (0: never, the default).
    pending_drop_timeout_seconds: float = Field(default=0.0, ge=0)
    # Housekeeping removes closed ballots and settled rating prompts older than this many days (0: keep them for good).
    ballot_retention_days: int = Field(default=0, ge=0)
    rating_prompt_retention_days: int = Field(default=0, ge=0)
    # Housekeeping removes chat messages older than this many days, except ones a player flagged that no admin has settled (0: keep them for good).
    chat_retention_days: int = Field(default=7, ge=0)
    # Voice through Discord: a bot token and the id of the Discord server (guild) whose voice channels the game may make. Both, or voice is off.
    discord_bot_token: str = ""
    discord_guild_id: str = Field(default="", pattern=r"^(\d{1,24})?$")
    # Housekeeping closes a voice room this many hours after it was made (players ask for a new one when they next join).
    voice_room_hours: int = Field(default=24, ge=1)
    # A game that sells Challenge Tokens sets this (at least 32 characters) and its backend credits purchases with
    # POST /api/server/challenge/purchase, sending it as "Authorization: Bearer <secret>". Empty: the call is off.
    challenge_purchase_secret: str = ""
    # The sites that may sign players in with this game (the engine as an OpenID Connect provider, for the game's store).
    # Empty: the provider is off and none of its addresses exist.
    oidc_clients: list[OidcClient] = []
    # The add-ons to use, by key (each must be one the game supports: ``Game(addons=...)``). Listing one adds its seed and assets to the
    # game's for good (see README, "Add-ons").
    addons: list[str] = []
    # Providers a player may sign in with instead of a password (each a [[external_providers]] section).
    external_providers: list[ExternalProvider] = []

    @field_validator("addons")
    @classmethod
    def _addon_keys(cls, values: list[str]) -> list[str]:
        for value in values:
            if not ADDON_KEY.fullmatch(value):
                raise ValueError(f"{value!r} is not an add-on key (2 to 32 lowercase letters, digits or _, starting with a letter)")
        if len(values) != len(set(values)):
            raise ValueError("an add-on is listed twice")
        return values

    @field_validator("external_providers")
    @classmethod
    def _names_are_unique(cls, value: list[ExternalProvider]) -> list[ExternalProvider]:
        names = [provider.name for provider in value]
        if len(names) != len(set(names)):
            raise ValueError("two external_providers share a name")
        if sum(provider.name_screen for provider in value) > 1:
            raise ValueError("only one of the external_providers may have name_screen = true")
        return value

    # A game whose store grants Challenge Tokens and items sets this (at least 32 characters) and the store's backend calls
    # POST /api/server/store/grant, sending it as "Authorization: Bearer <secret>". Empty: the call is off.
    store_grant_secret: str = ""

    @field_validator("challenge_purchase_secret", "store_grant_secret")
    @classmethod
    def _secret_is_long_enough(cls, value: str, info) -> str:
        if value and len(value) < 32:
            raise ValueError(f"{info.field_name} must be at least 32 characters (or empty, to turn the call off)")
        return value

    @field_validator("oidc_clients")
    @classmethod
    def _clients_are_unique(cls, values: list[OidcClient]) -> list[OidcClient]:
        ids = [value.client_id for value in values]
        if len(ids) != len(set(ids)):
            raise ValueError("oidc_clients: every client_id must be different")
        return values


def _problems(error: ValidationError) -> str:
    """One line for each thing wrong: the setting's name and what is wrong with it, never the value that was given."""
    lines = []
    for problem in error.errors(include_input=False, include_url=False, include_context=False):
        name = ".".join(str(part) for part in problem["loc"]) or "(the file)"
        lines.append(f"  {name}: {problem['msg']}")
    return "\n".join(lines)


def load_settings(path: str | os.PathLike | None = None) -> Settings:
    """Read the settings file. Anything wrong raises ``SettingsError``, whose message holds no value from the file."""
    path = Path(path or os.environ.get("TERRAFORMA_SETTINGS", "settings.toml"))
    # `from None` throughout: the original error (pydantic's quotes the value it refused) must not appear in a traceback or a log.
    try:
        with path.open("rb") as file:
            document = tomllib.load(file)
    except FileNotFoundError:
        raise SettingsError(f"There is no settings file at {path}. A secrets file has to be mounted there (or named in TERRAFORMA_SETTINGS).") from None
    except IsADirectoryError:
        raise SettingsError(
            f"{path} is a directory, not a file. A file mounted into the container whose source does not exist on the host shows up like this: "
            "put the settings file in place first."
        ) from None
    except PermissionError:
        raise SettingsError(f"The settings file {path} can't be read: permission denied. It must be readable by the user the game runs as.") from None
    except tomllib.TOMLDecodeError as error:
        raise SettingsError(f"The settings file {path} is not valid TOML: {error}. (Its contents are not shown: it holds secrets.)") from None
    except UnicodeDecodeError:
        raise SettingsError(f"The settings file {path} is not UTF-8 text.") from None
    except OSError as error:
        raise SettingsError(f"The settings file {path} can't be read ({error.strerror or type(error).__name__}).") from None
    try:
        return Settings(**document)
    except ValidationError as error:
        raise SettingsError(f"The settings file {path} has {error.error_count()} problem(s). The values are not shown: the file holds secrets.\n{_problems(error)}") from None
