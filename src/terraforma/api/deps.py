"""What the calls depend on: a database session, the logged-in account, the caller's address."""

from collections.abc import AsyncIterator
from typing import Annotated

from fastapi import Depends, HTTPException, Request, status
from starlette.requests import HTTPConnection
from sqlalchemy.ext.asyncio import AsyncSession

from ..accounts.hooks import SignIn
from ..economy import Economy, TeamGold
from ..storage.hooks import NoStorage, Storage
from ..guild.fees import Fees
from ..marketplace.hooks import Marketplace
from ..contracts.hooks import Contracts
from ..alliances.hooks import Alliances
from ..relations.hooks import Relations
from ..pvp.hooks import PvpZones
from ..market.hooks import Market
from ..guild.hooks import Guild
from ..quests.hooks import ManualQuests, Needs, RotatingQuests, WeeklyQuests
from ..heroes.hooks import Roster, Start
from ..disuse.hooks import Disuse
from ..npcs.hooks import Npcs
from ..npcs.inn import Inn
from ..reach.hooks import Reach
from ..towns.hooks import Towns
from ..fights.rules import Rules
from ..gamestate.document import Section
from ..models import Account
from ..names.screen import Screener
from ..playtime import service as playtime
from .security import SESSION_ACCOUNT, SESSION_VERSION, csrf_matches, refuse_if_suspended


async def get_db(request: Request) -> AsyncIterator[AsyncSession]:
    """A session in a transaction: committed when the call succeeds, rolled back when it fails."""
    async with request.app.state.sessionmaker() as session:
        # What the dialog tags that reach a game's rules need (``npcs.state.DialogState``), without passing it through every call.
        session.info["weekly_quests"] = get_weekly_quests(request)
        session.info["rotating_quests"] = get_rotating_quests(request)
        session.info["manual_quests"] = get_manual_quests(request)
        async with session.begin():
            yield session


# scope="function": the transaction is committed when the call's function returns, before the answer is sent. (By default a
# yield dependency exits after the answer has gone out, so a browser reading straight after a write could see the old data.)
Db = Annotated[AsyncSession, Depends(get_db, scope="function")]


def get_rules(request: Request) -> Rules:
    """The game's fight rules (the engine's own when the app runs without a game)."""
    game = request.app.state.game
    return game.rules if game else Rules()


GameRules = Annotated[Rules, Depends(get_rules)]


def get_economy(request: Request) -> Economy:
    """The game's economy (gold on the team, when the app runs without a game)."""
    game = request.app.state.game
    return game.economy if game else TeamGold()


GameEconomy = Annotated[Economy, Depends(get_economy)]


def get_storage(request: Request) -> Storage:
    """The game's storage rule (no storage, when the app runs without a game)."""
    game = request.app.state.game
    return game.storage if game else NoStorage()


GameStorage = Annotated[Storage, Depends(get_storage)]


def get_fees(request: Request) -> Fees:
    """The game's guild fee rule (the base price to everyone, when the app runs without a game)."""
    game = request.app.state.game
    return game.fees if game else Fees()


GameFees = Annotated[Fees, Depends(get_fees)]


def get_marketplace(request: Request) -> Marketplace:
    """The game's marketplace rules (the engine's defaults, when the app runs without a game)."""
    game = request.app.state.game
    return game.marketplace if game else Marketplace()


GameMarketplace = Annotated[Marketplace, Depends(get_marketplace)]


def get_contracts(request: Request) -> Contracts:
    """The game's contract rules (the engine's standard terms, when the app runs without a game)."""
    game = request.app.state.game
    if game:
        return game.contracts
    from ..contracts.terms import StandardTerms

    return StandardTerms()


GameContracts = Annotated[Contracts, Depends(get_contracts)]


def get_relations(request: Request) -> Relations:
    """The game's relationships rules (the engine's defaults, when the app runs without a game)."""
    game = request.app.state.game
    return game.relations if game else Relations()


GameRelations = Annotated[Relations, Depends(get_relations)]


def get_towns(request: Request) -> Towns:
    """The game's town rules (the engine's defaults, when the app runs without a game)."""
    game = request.app.state.game
    return game.towns if game else Towns()


GameTowns = Annotated[Towns, Depends(get_towns)]


def get_pvp(request: Request) -> PvpZones:
    """The game's PvP zones (the engine's default, PvP nowhere, when the app runs without a game)."""
    game = request.app.state.game
    return game.pvp if game else PvpZones()


GamePvp = Annotated[PvpZones, Depends(get_pvp)]


def get_alliances(request: Request) -> Alliances:
    """The game's alliance rules (the engine's defaults, when the app runs without a game)."""
    game = request.app.state.game
    return game.alliances if game else Alliances()


GameAlliances = Annotated[Alliances, Depends(get_alliances)]


def get_weekly_quests(request: Request) -> WeeklyQuests:
    """The game's weekly quest rules (the engine's defaults, which generate none, when the app runs without a game)."""
    game = request.app.state.game
    return game.weekly_quests if game else WeeklyQuests()


GameWeeklyQuests = Annotated[WeeklyQuests, Depends(get_weekly_quests)]


def get_rotating_quests(request: Request) -> RotatingQuests:
    """The game's rotating quest rules (the engine's defaults, which make none and penalize nothing, when the app runs without a game)."""
    game = request.app.state.game
    return game.rotating_quests if game else RotatingQuests()


GameRotatingQuests = Annotated[RotatingQuests, Depends(get_rotating_quests)]


def get_manual_quests(request: Request) -> ManualQuests:
    """The game's rules for its admins' events (the engine's defaults, which let anyone enter and penalize nothing, without a game)."""
    game = request.app.state.game
    return game.manual_quests if game else ManualQuests()


GameManualQuests = Annotated[ManualQuests, Depends(get_manual_quests)]


def get_state_sections(request: Request) -> dict[str, Section]:
    """The sections of the settings document the game registered, by name (``create_app`` checked the names)."""
    return request.app.state.state_sections


GameStateSections = Annotated[dict[str, Section], Depends(get_state_sections)]


def get_installed_modules(request: Request) -> list[str]:
    """The keys of the add-ons this server runs, in layer order (what an export records and an import must match)."""
    return [addon.key for addon in request.app.state.addons]


InstalledModules = Annotated[list[str], Depends(get_installed_modules)]


def get_needs(request: Request) -> Needs:
    """The game's quest needs (the engine's default, which lists no bands, when the app runs without a game)."""
    game = request.app.state.game
    return game.needs if game else Needs()


GameNeeds = Annotated[Needs, Depends(get_needs)]


async def current_account(request: Request, db: Db) -> Account:
    """For calls that only read: the logged-in account, or 401."""
    account_id = request.session.get(SESSION_ACCOUNT)
    account = await db.get(Account, account_id) if account_id is not None else None
    if account is None or request.session.get(SESSION_VERSION) != account.session_version:
        if account_id is not None:  # a stale login ends; a visitor mid-way through an external sign-in keeps theirs
            request.session.clear()
        raise HTTPException(status.HTTP_401_UNAUTHORIZED, "not logged in")
    if account.is_blocked():  # (its logins ended when it was suspended; this keeps one that somehow survived out)
        request.session.clear()
        refuse_if_suspended(account)
    return account


async def acting_account(request: Request, account: Annotated[Account, Depends(current_account)]) -> Account:
    """For calls that change something: logged in, and the CSRF token matches. The call is the player's input, so it credits play time."""
    if not csrf_matches(request):
        raise HTTPException(status.HTTP_403_FORBIDDEN, "missing or wrong CSRF token")
    # Its own short transaction, committed before the call starts, so it never holds a lock the call's own sessions need.
    async with request.app.state.sessionmaker() as session, session.begin():
        await playtime.credit_input(session, get_rules(request), account.id)
    return account


async def admin_account(account: Annotated[Account, Depends(acting_account)]) -> Account:
    """For the few calls only an admin may make (logged in, CSRF token matching, ``is_admin`` set by the game's own setup)."""
    if not account.is_admin:
        raise HTTPException(status.HTTP_403_FORBIDDEN, "administrators only")
    return account


async def viewer_id(request: Request, db: Db) -> int | None:
    """For public pages that no login is needed to see: the id of the logged-in account looking, or None for anyone else (a bad login is no error here)."""
    account_id = request.session.get(SESSION_ACCOUNT)
    account = await db.get(Account, account_id) if account_id is not None else None
    if account is None or account.is_blocked() or request.session.get(SESSION_VERSION) != account.session_version:
        return None
    return account.id


def get_screener(request: Request) -> Screener | None:
    """What screens the names players type: the app's rules (``Rules.screen_name``) and, when a provider has ``name_screen`` on, its name check."""
    return getattr(request.app.state, "screener", None)


Screen = Annotated[Screener | None, Depends(get_screener)]
CurrentAccount = Annotated[Account, Depends(current_account)]
Viewer = Annotated[int | None, Depends(viewer_id)]
ActingAccount = Annotated[Account, Depends(acting_account)]
AdminAccount = Annotated[Account, Depends(admin_account)]


def client_address(request: HTTPConnection) -> str:
    """The caller's IP (behind a proxy, ProxyHopsMiddleware sets it from X-Forwarded-For when `trusted_proxy_hops` says to)."""
    return request.client.host if request.client else "unknown"


def get_npcs(request: Request) -> Npcs:
    """The game's rules for what an NPC's dialog does with the tags the engine leaves to it."""
    game = request.app.state.game
    return game.npcs if game else Npcs()


GameNpcs = Annotated[Npcs, Depends(get_npcs)]


def get_disuse(request: Request) -> Disuse:
    """The game's scene for a hero that holds something disused (the engine's black screen when the app runs without a game)."""
    game = request.app.state.game
    return game.disuse if game else Disuse()


GameDisuse = Annotated[Disuse, Depends(get_disuse)]


def get_reach(request: Request) -> Reach:
    """The game's rules for what a hero can reach (the engine's default ranges when the app runs without a game)."""
    game = request.app.state.game
    return game.reach if game else Reach()


GameReach = Annotated[Reach, Depends(get_reach)]


def get_market(request: Request) -> Market:
    """The game's shop rules (the engine's default stock and prices when the app runs without a game)."""
    game = request.app.state.game
    return game.market if game else Market()


GameMarket = Annotated[Market, Depends(get_market)]


def get_guild(request: Request) -> Guild:
    """The game's rule for who may ask to join whose party (allies only when the app runs without a game)."""
    game = request.app.state.game
    return game.guild if game else Guild()


GameGuild = Annotated[Guild, Depends(get_guild)]


def get_inn(request: Request) -> Inn:
    """The game's rule for who pays at an inn (each team pays its own when the app runs without a game)."""
    game = request.app.state.game
    return game.inn if game else Inn()


GameInn = Annotated[Inn, Depends(get_inn)]


def get_roster(request: Request) -> Roster:
    """The game's rule for changing the heroes of a saved team (no removing, replacing or moving when the app runs without a game)."""
    game = request.app.state.game
    return game.roster if game else Roster()


GameRoster = Annotated[Roster, Depends(get_roster)]


def sign_in_of(request: Request) -> SignIn:
    """The game's sign-in choices (the engine's defaults, when the app runs without a game)."""
    game = request.app.state.game
    return game.sign_in if game else SignIn()


def get_start(request: Request) -> Start:
    """The game's places for a new team to start at (none, so the hub, when the app runs without a game)."""
    game = request.app.state.game
    return game.start if game else Start()


GameStart = Annotated[Start, Depends(get_start)]
