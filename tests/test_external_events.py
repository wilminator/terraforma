"""The provider telling this site a person deleted their account there: a signed message, checked, then the person is unlinked and logged out."""

import time

import httpx2 as httpx
import jwt
import pytest
from cryptography.hazmat.primitives.asymmetric import ec
from pydantic import ValidationError

from terraforma import wallclock
from terraforma.settings import ExternalProvider

from .helpers import expect
from .test_external_signin import ISSUER, KEY, SUBJECT, FakeProvider, identities_in_db, jwk, new_player, provider

pytestmark = pytest.mark.accounts

DELETED = f"{ISSUER}/events/account-deleted"
OTHER_KEY = ec.generate_private_key(ec.SECP256R1())


class EventsProvider(FakeProvider):
    """The sign-in provider plus its published settings and key set."""

    def __init__(self):
        super().__init__()

    def handle(self, request: httpx.Request) -> httpx.Response:
        if request.url.path == "/.well-known/openid-configuration":
            return httpx.Response(200, json={"issuer": ISSUER, "authorization_endpoint": f"{ISSUER}/authorize", "token_endpoint": f"{ISSUER}/token", "jwks_uri": f"{ISSUER}/jwks"})
        return super().handle(request)


@pytest.fixture
def idp():
    return EventsProvider()


@pytest.fixture
def client(app_client, idp):
    # No endpoints given here: the key set's address is read from the provider's published settings.
    app_client.app.state.settings.external_providers = [events_provider()]
    app_client.app.state.http_client = httpx.AsyncClient(transport=httpx.MockTransport(idp.handle))
    return app_client


def events_provider(**changes) -> ExternalProvider:
    return ExternalProvider(name="fake", label="Fake", issuer=ISSUER, client_id="client-1", client_secret="client-secret-1", deletion_events=True, **changes)


def event(sub=SUBJECT, *, key=KEY, algorithm="ES256", headers=None, events=None, **changes) -> str:
    now = int(time.time())
    claims = {"iss": ISSUER, "aud": "client-1", "iat": now, "exp": now + 300, "jti": "j1", "events": {DELETED: {"sub": sub}} if events is None else events, **changes}
    return jwt.encode({k: v for k, v in claims.items() if v is not None}, key, algorithm=algorithm, headers={"kid": "k1", "typ": "secevent+jwt", **(headers or {})})


def post(client, token):
    return client.post("/api/external/fake/events", json={"token": token})


def logged_in(client) -> bool:
    return client.get("/api/external/identities").status_code == 200


# --- settings --------------------------------------------------------------------------------------------------------------

def test_deletion_events_are_off_by_default_and_only_for_openid_connect():
    assert provider().deletion_events is False
    events_provider()
    with pytest.raises(ValidationError):
        ExternalProvider(name="steam", label="Steam", kind="steam", deletion_events=True)
    with pytest.raises(ValidationError):
        provider(jwks_uri="http://idp.example.com/keys")
    # Endpoints given by hand leave nowhere to find the keys, so they must be given too.
    with pytest.raises(ValidationError):
        provider(deletion_events=True, jwks_uri=None)
    provider(deletion_events=True, jwks_uri=f"{ISSUER}/jwks")


# --- the message ------------------------------------------------------------------------------------------------------------

UNLINKED = f"{ISSUER}/events/account-unlinked"


@pytest.mark.parametrize("kind", [DELETED, UNLINKED], ids=["deleted", "unlinked"])
def test_a_known_person_is_erased_before_the_200(client, idp, kind):
    """A 200 says "everything is deleted" and the provider forgets the message, so it comes only once the erase is committed."""
    from sqlalchemy import func, select

    from terraforma.models import Account
    from terraforma.testing import in_app_db

    new_player(client, idp)
    assert logged_in(client) and identities_in_db(client) == [("fake", SUBJECT, "kim@example.com")]
    assert expect(post(client, event(events={kind: {"sub": SUBJECT}})), 200).json() == {"ok": True}
    assert identities_in_db(client) == []
    assert in_app_db(client, lambda db: db.scalar(select(func.count()).select_from(Account))) == 0
    assert not logged_in(client)
    expect(post(client, event(events={kind: {"sub": SUBJECT}})), 200)  # asked again (the provider retries): nobody left, still 200


def test_an_admin_is_never_erased_by_a_message_alone(client, idp):
    from sqlalchemy import select

    from terraforma.models import Account
    from terraforma.testing import in_app_db

    new_player(client, idp)

    async def promote(db):
        (await db.scalar(select(Account))).is_admin = True

    in_app_db(client, promote)
    assert expect(post(client, event()), 500).json()["ok"] is False
    assert identities_in_db(client) == [("fake", SUBJECT, "kim@example.com")]  # the link stays, so a replay finds the person
    assert not logged_in(client)  # but their logins end


@pytest.mark.parametrize("kind", [DELETED, UNLINKED], ids=["deleted", "unlinked"])
def test_an_unknown_person_gets_200(client, kind):
    assert expect(post(client, event(events={kind: {"sub": "nobody"}})), 200).json() == {"ok": True}


def test_other_events_are_accepted_and_ignored(client, idp):
    new_player(client, idp)
    assert expect(post(client, event(events={f"{ISSUER}/events/supporter-changed": {"sub": SUBJECT}})), 200).json() == {"ok": True}
    assert expect(post(client, event(events={})), 200).json() == {"ok": True}
    assert logged_in(client) and len(identities_in_db(client)) == 1


def test_a_deletion_without_a_subject_is_refused(client):
    for bad in ({}, {"sub": 5}, {"sub": ""}, "x"):
        expect(post(client, event(events={DELETED: bad})), 400)


@pytest.mark.parametrize(
    "token",
    [
        event(key=OTHER_KEY),  # signed by someone else
        event(algorithm="ES384", key=ec.generate_private_key(ec.SECP384R1())),  # only ES256 is accepted
        event(aud="client-2"),
        event(iss="https://evil.test"),
        event(exp=int(time.time()) - 3600),
        event(exp=None),
        event(jti=None),
        event(headers={"typ": "JWT"}),
        event(headers={"kid": "k2"}),
        "not-a-token",
        jwt.encode({"iss": ISSUER, "aud": "client-1", "exp": int(time.time()) + 300, "iat": 1, "events": {DELETED: {"sub": SUBJECT}}}, "a-shared-secret-of-at-least-32-bytes!", algorithm="HS256", headers={"kid": "k1", "typ": "secevent+jwt"}),
    ],
    ids=["other-key", "es384", "audience", "issuer", "expired", "no-expiry", "no-jti", "type", "unknown-key", "garbage", "shared-secret"],
)
def test_a_message_that_does_not_check_out_changes_nothing(client, idp, token):
    new_player(client, idp)
    expect(post(client, token), 400)
    assert logged_in(client) and len(identities_in_db(client)) == 1


def test_the_unsigned_algorithm_is_refused(client, idp):
    new_player(client, idp)
    token = jwt.encode({"iss": ISSUER, "aud": "client-1", "iat": 1, "exp": int(time.time()) + 300, "events": {DELETED: {"sub": SUBJECT}}}, None, algorithm="none", headers={"kid": "k1", "typ": "secevent+jwt"})
    expect(post(client, token), 400)
    assert logged_in(client)


def test_keys_that_cannot_be_fetched_refuse_the_message(client, idp):
    idp.keys_status = 500
    expect(post(client, event()), 400)


def test_a_rotated_key_is_found_by_its_id(client, idp):
    idp.keys = [jwk(OTHER_KEY, "k0"), jwk(KEY)]
    expect(post(client, event()), 200)


def test_a_provider_without_deletion_events_has_no_such_call(client):
    client.app.state.settings.external_providers = [events_provider().model_copy(update={"deletion_events": False})]
    expect(post(client, event()), 404)
    expect(client.post("/api/external/other/events", json={"token": event()}), 404)


def test_the_body_is_strict(client):
    expect(client.post("/api/external/fake/events", json={"token": event(), "extra": 1}), 422)
    expect(client.post("/api/external/fake/events", json={"token": 5}), 422)
    expect(client.post("/api/external/fake/events", json={"token": ""}), 422)


# --- the lookup ---------------------------------------------------------------------------------------------------------------

def lookup(client, token):
    return client.post("/api/external/fake/account-lookup", json={"token": token})


def asking(sub=SUBJECT, **changes) -> str:
    return _signed({"sub": sub, **changes})


def _signed(claims: dict, typ="account-lookup+jwt") -> str:
    now = int(time.time())
    every = {"iss": ISSUER, "aud": "client-1", "iat": now, "exp": now + 300, "jti": "j2", **claims}
    return jwt.encode({k: v for k, v in every.items() if v is not None}, KEY, algorithm="ES256", headers={"kid": "k1", "typ": typ})


def test_the_lookup_says_whether_the_person_has_an_account_here(client, idp):
    assert expect(lookup(client, asking()), 200).json() == {"exists": False}
    new_player(client, idp)
    assert expect(lookup(client, asking()), 200).json() == {"exists": True, "summary": "an account with 0 teams"}
    assert expect(lookup(client, asking("someone-else")), 200).json() == {"exists": False}


def test_the_lookup_changes_nothing(client, idp):
    new_player(client, idp)
    expect(lookup(client, asking()), 200)
    assert logged_in(client) and len(identities_in_db(client)) == 1


def test_a_lookup_that_does_not_check_out_is_refused(client):
    expect(lookup(client, _signed({"sub": SUBJECT}, typ="secevent+jwt")), 400)  # an event cannot pass as a lookup
    expect(post(client, _signed({"events": {DELETED: {"sub": SUBJECT}}})), 400)  # nor a lookup as an event
    expect(lookup(client, asking(aud="client-2")), 400)
    expect(lookup(client, asking(jti=None)), 400)
    expect(lookup(client, asking(sub=None)), 400)
    expect(lookup(client, asking(sub=5)), 400)
    expect(lookup(client, "not-a-token"), 400)
    expect(client.post("/api/external/fake/account-lookup", json={"token": "x", "extra": 1}), 422)


def test_the_lookup_is_off_without_deletion_events(client):
    client.app.state.settings.external_providers = [events_provider().model_copy(update={"deletion_events": False})]
    expect(lookup(client, asking()), 404)


# --- suspension -------------------------------------------------------------------------------------------------------------

SUSPENDED = f"{ISSUER}/events/account-suspended"
REINSTATED = f"{ISSUER}/events/account-reinstated"


def suspension(kind, sub=SUBJECT):
    return event(events={kind: {"sub": sub}})


def test_a_suspension_ends_the_logins_and_blocks_every_way_in_until_reinstated(client, idp):
    from .test_external_signin import PASSWORD, outcome, sign_in

    new_player(client, idp, password=PASSWORD)
    assert logged_in(client)
    assert expect(post(client, suspension(SUSPENDED)), 200).json() == {"ok": True}
    assert not logged_in(client)
    # nothing is deleted
    assert identities_in_db(client) == [("fake", SUBJECT, "kim@example.com")]
    # the password does not get in, nor does the provider
    assert expect(client.post("/api/login", json={"username": "Kim", "password": PASSWORD}), 403).json()["detail"] == "Please sign in again."
    assert outcome(sign_in(client, idp)) == {"external": "error", "reason": "suspended"}
    assert not logged_in(client)
    # asked again: the same
    expect(post(client, suspension(SUSPENDED)), 200)
    # reinstated: both work again
    assert expect(post(client, suspension(REINSTATED)), 200).json() == {"ok": True}
    token = expect(client.post("/api/login", json={"username": "Kim", "password": PASSWORD}), 200).json()["csrf_token"]
    assert logged_in(client)
    client.post("/api/logout", headers={"X-CSRF-Token": token})
    assert outcome(sign_in(client, idp))["external"] == "done"


def test_a_suspension_or_reinstatement_of_an_unknown_person_is_answered_200(client):
    assert expect(post(client, suspension(SUSPENDED, "nobody")), 200).json() == {"ok": True}
    assert expect(post(client, suspension(REINSTATED, "nobody")), 200).json() == {"ok": True}


def test_a_suspension_without_a_subject_is_refused(client):
    for bad in ({}, {"sub": 5}, {"sub": ""}):
        expect(post(client, event(events={SUSPENDED: bad})), 400)


def test_only_the_provider_that_suspended_an_account_reinstates_it(client, idp):
    from sqlalchemy import select

    from terraforma.models import Account

    from terraforma.testing import in_app_db

    new_player(client, idp)
    expect(post(client, suspension(SUSPENDED)), 200)

    async def set_other(db):
        (await db.scalar(select(Account))).suspended_by = "another"

    in_app_db(client, set_other)
    expect(post(client, suspension(REINSTATED)), 200)

    async def who(db):
        return (await db.scalar(select(Account))).suspended_by

    assert in_app_db(client, who) == "another"


def test_a_suspended_account_is_refused_even_by_a_login_that_somehow_survived(client, idp):
    from sqlalchemy import select

    from terraforma.models import Account
    from terraforma.testing import in_app_db

    new_player(client, idp)

    async def mark(db):
        (await db.scalar(select(Account))).suspended_by = "fake"  # without moving the session version on

    in_app_db(client, mark)
    assert expect(client.get("/api/external/identities"), 403).json()["detail"] == "Please sign in again."
    assert not logged_in(client)  # and the login is gone


# --- bans: kind, end, hidden names, queues, and the ways a block ends -------------------------------------------------------------

def block(kind="ban", until=None, sub=SUBJECT):
    payload = {"sub": sub, "kind": kind}
    if until is not None:
        payload["until"] = until
    return event(events={SUSPENDED: payload})


def the_account(client, change=None):
    """The account's block fields and name states, read (and, with $change, first changed) in the app's database."""
    from sqlalchemy import select

    from terraforma.models import Account, BlockHidden
    from terraforma.heroes.models import Team
    from terraforma.testing import in_app_db

    async def read(db):
        account = await db.scalar(select(Account))
        if change:
            change(account)
            await db.flush()
        teams = [(each.name, each.name_ok) for each in await db.scalars(select(Team).order_by(Team.id))]
        hidden = len(list(await db.scalars(select(BlockHidden))))
        return account.suspended_by, account.suspended_kind, account.suspended_until, account.name_ok, teams, hidden

    return in_app_db(client, read)


def two_teams(client):
    from sqlalchemy import select

    from terraforma.heroes.models import Team
    from terraforma.models import Account
    from terraforma.testing import in_app_db

    async def make(db):
        account = await db.scalar(select(Account))
        db.add(Team(account_id=account.id, name="Fine", name_key="fine", name_ok=True))
        db.add(Team(account_id=account.id, name="Rude", name_key="rude", name_ok=False))
        db.add(Team(account_id=account.id, name="Unchecked", name_key="unchecked", name_ok=None))

    in_app_db(client, make)


def test_a_ban_is_remembered_with_its_kind_and_end_and_hides_the_names_until_it_is_lifted(client, idp):
    new_player(client, idp)
    two_teams(client)
    before = the_account(client)
    assert before[:2] == (None, None) and before[3] is None  # (the handle was never screened)
    expect(post(client, block("ban", until=wallclock.timestamp() + 3600)), 200)
    provider_, kind, until, handle_ok, teams, hidden = the_account(client)
    assert (provider_, kind, handle_ok) == ("fake", "ban", False)
    assert 3500 < until.timestamp() - wallclock.timestamp() < 3700
    # every name is hidden from others; the rude one was hidden already and is not remembered twice
    assert teams == [("Fine", False), ("Rude", False), ("Unchecked", False)] and hidden == 3
    # the same message again changes nothing (but its end)
    expect(post(client, block("ban", until=wallclock.timestamp() + 7200)), 200)
    assert the_account(client)[5] == 3
    expect(post(client, suspension(REINSTATED)), 200)
    assert the_account(client) == (None, None, None, None, [("Fine", True), ("Rude", False), ("Unchecked", None)], 0)


def test_a_permanent_ban_has_no_end_and_a_short_until_counts_from_now(client, idp):
    new_player(client, idp)
    expect(post(client, block("ban")), 200)
    assert the_account(client)[:3] == ("fake", "ban", None)
    expect(post(client, block("suspended", until=900)), 200)
    _, kind, until, *_ = the_account(client)
    assert kind == "suspended" and 800 < until.timestamp() - wallclock.timestamp() < 1000
    expect(post(client, block("something-new", until="soon")), 200)  # unknown kinds and strange ends are not refusals
    assert the_account(client)[1:3] == ("suspended", None)


def test_an_age_hold_never_ends_by_the_clock_because_its_until_is_the_deletion_date(client, idp, later):
    new_player(client, idp)
    expect(post(client, block("age_hold", until=wallclock.timestamp() + 14 * 86400)), 200)
    _, kind, until, *_ = the_account(client)
    assert (kind, until) == ("age_hold", None)
    from terraforma.housekeeping import ended_account_blocks
    from terraforma.testing import in_app_db

    later(15 * 86400)  # past the deletion date: the provider's account-deleted message, not the clock, ends this
    assert in_app_db(client, lambda db: ended_account_blocks(db, wallclock.timestamp(), client.app.state.settings)) == 0
    assert the_account(client)[0] == "fake"
    expect(post(client, event(events={REINSTATED: {"sub": SUBJECT}})), 200)  # a parent cleared a mistaken signal
    assert the_account(client)[0] is None


def test_a_block_whose_end_has_passed_is_lifted_at_the_next_login(client, idp, later):
    from .test_external_signin import PASSWORD

    new_player(client, idp, password=PASSWORD)
    two_teams(client)
    expect(post(client, block("ban", until=wallclock.timestamp() + 3600)), 200)
    expect(client.post("/api/login", json={"username": "Kim", "password": PASSWORD}), 403)

    later(7200)
    expect(client.post("/api/login", json={"username": "Kim", "password": PASSWORD}), 200)
    assert the_account(client) == (None, None, None, None, [("Fine", True), ("Rude", False), ("Unchecked", None)], 0)


def test_housekeeping_lifts_a_block_whose_end_has_passed(client, idp, later):
    from terraforma import wallclock
    from terraforma.housekeeping import ended_account_blocks
    from terraforma.testing import in_app_db

    new_player(client, idp)
    two_teams(client)
    expect(post(client, block("suspended", until=3600)), 200)
    assert in_app_db(client, lambda db: ended_account_blocks(db, wallclock.timestamp(), client.app.state.settings)) == 0  # not yet

    later(7200)
    assert in_app_db(client, lambda db: ended_account_blocks(db, wallclock.timestamp(), client.app.state.settings)) == 1
    assert the_account(client)[0] is None and the_account(client)[5] == 0


def test_a_sign_in_token_issued_after_the_block_began_lifts_it_and_an_older_one_does_not(client, idp, later):
    from .test_external_signin import outcome, sign_in

    new_player(client, idp)
    expect(post(client, block("ban")), 200)
    assert outcome(sign_in(client, idp)) == {"external": "error", "reason": "suspended"}
    assert the_account(client)[0] == "fake"
    later(5)  # (the provider would not issue a token while the block is on, so one issued later means it was lifted)
    assert outcome(sign_in(client, idp))["external"] == "done"
    assert the_account(client)[0] is None


def test_a_banned_account_leaves_the_monster_queue(client, idp):
    from sqlalchemy import select

    from terraforma import wallclock
    from terraforma.models import Account
    from terraforma.monsterplay.models import MonsterVolunteer
    from terraforma.testing import in_app_db

    new_player(client, idp)

    async def queue(db):
        db.add(MonsterVolunteer(account_id=(await db.scalar(select(Account))).id, queued_at=wallclock.now(), checked_in=wallclock.now()))

    in_app_db(client, queue)

    async def waiting(db):
        return len(list(await db.scalars(select(MonsterVolunteer))))

    assert in_app_db(client, waiting) == 1
    expect(post(client, block("ban")), 200)
    assert in_app_db(client, waiting) == 0
