"""Erasing a person: every piece of server data held for an account, when its sign-in provider says the person deleted it.

``erase(db, account, game)`` is what ``account-deleted`` and ``account-unlinked`` (``accounts.external_events``) run. It deletes the
account, its heroes and teams and everything that hangs off them, including the local password, bans and chat flags, and settles what
other people had a stake in (shared fights, alliances, trades with escrow, parcels, parties). It runs in the caller's transaction, so it
is all of it or none: the provider is answered 200 only after the commit.

How it works, in this order:

1. **The game's own erasers** (``Game.erasers``, a public interface the license exception covers) run first, while the teams and heroes
   are still there, so a game that keeps its own rows about a person can delete them. A game that stores account data and registers
   none leaves that data behind.
2. **The shared things**, each by a rule Mike approved (2026-11-16, "take your recommendations"): fights other players were in keep
   their log with the person unlinked, an alliance's commander seat passes on, open offers and contracts are cancelled with the other
   side's escrow returned, parcels on their way go back or on, and a party goes on without the person's teams.
3. **The cascade**: every row that still points at the account, its teams or its heroes (found from the database's own foreign keys, so
   it is the same on every database) is deleted, children first, except the few columns in ``NULLIFY``, which are cleared instead.

``tests/test_erase.py`` walks the tables and fails when one that reaches a person is not named in ``OWNED``, ``SHARED`` or ``KEPT``, so a
new table that forgets the erase breaks the build.
"""

import logging
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field

from sqlalchemy import Table, delete, func, or_, select, update
from sqlalchemy.ext.asyncio import AsyncSession

from ..alliances import service as alliances_service
from ..alliances.hooks import SUBCOMMANDER, Alliances
from ..alliances.models import Alliance, AllianceInvite, AllianceMember, Ballot, BallotVote
from ..contracts.models import Bounty, Contract
from ..db.base import Base
from ..delivery import service as delivery_service
from ..delivery.models import TRANSIT, Shipment
from ..economy import Economy, TeamGold
from ..escrow import service as escrow_service
from ..escrow.models import HELD, Escrow
from ..fights.models import FightParticipant, FightRecord, PendingDrop
from ..fighttags.models import AllianceKept, AllianceTop
from ..heroes.models import Hero, Team, TeamMember
from ..marketplace.models import Listing
from ..models import Account
from ..monsterplay.models import MonsterSeat
from ..parties.models import Party, PartyTeam
from ..relations import service as relations_service
from ..relations.hooks import Ref
from ..standing.models import StandingStatus
from ..storage.hooks import NoStorage, Storage
from ..trading.models import TradeRecord

log = logging.getLogger(__name__)

#: What other players see where the person was.
DELETED = "Deleted player"
CHUNK = 500


class EraseError(Exception):
    """The person can't be erased (yet): the message says why. The caller answers the provider with an error so it tries again later."""


@dataclass
class Erasing:
    """Who is being erased, as a game's eraser sees it. ``team_ids`` and ``hero_ids`` are the ones the account owns."""

    account_id: int
    team_ids: list[int]
    hero_ids: list[int]
    economy: Economy = field(default_factory=TeamGold)
    storage: Storage = field(default_factory=NoStorage)
    alliances: object = None  # the game's ``Alliances`` hooks


#: A game's eraser: it deletes the game's own rows about the person (the teams and heroes are still there when it runs).
Eraser = Callable[[AsyncSession, Erasing], Awaitable[None]]

#: Columns that point at a person but hold a record other people rely on, so the erase clears them (to NULL) instead of deleting the row.
NULLIFY = frozenset({
    ("state_planned", "edited_by"),      # an admin's plan stays; who edited it goes
    ("state_snapshots", "committed_by"),  # the settings history stays
    ("escrows", "settled_to"),            # an escrow the other side paid out stays; who got it goes
    ("listings", "buyer_team_id"),        # a sold listing stays for its seller
    ("shipments", "from_team_id"),        # a parcel on its way stays for the one it is for
})

#: Tables that hold rows only about the person (they are deleted by the cascade, or by a rule above it).
OWNED = frozenset({
    "accounts", "block_hidden", "challenge_balances", "challenge_ledger", "chat_bans", "chat_flags", "chat_messages", "chat_mutes",
    "external_identities", "fighters", "follows", "monster_lockouts", "monster_seats", "monster_volunteers", "oidc_codes",
    "oidc_subjects", "oidc_tokens", "parcels", "play_times", "player_profiles", "player_settings", "profile_bans",
    "remembered_browsers", "store_grants", "webauthn_keys",
    "heroes", "hero_abilities", "hero_equipment", "hero_items", "hero_set_aside", "disuse_talks", "npc_talks", "team_members",
    "pending_drop_choices", "teams", "team_profiles", "guild_standing", "manual_entries", "quest_markers", "quest_records",
    "scripted_fights", "team_slot_quests", "quest_boss_fights", "weekly_quests", "town_notices", "town_teams", "visited_towns",
    "party_requests", "alliance_alumni", "alliance_ballot_voters", "coliseum_bouts", "escrows", "escrow_items", "listing_asks",
    "contract_terms", "shipment_items",
})

#: Tables that other people also have a stake in, so a rule above handles them (see ``erase``).
SHARED = frozenset({
    "fights", "fight_participants", "fight_teams", "team_tags", "team_kept", "alliance_tops", "alliance_kept", "pending_drops",
    "rating_prompts", "relationships", "standing_statuses", "trades", "storage_items", "parties", "party_teams", "join_offers",
    "alliances", "alliance_members", "alliance_invites", "alliance_ballots", "alliance_ballot_votes", "listings", "contracts",
    "bounties", "shipments", "manual_quests", "state_planned", "state_snapshots", "state_live",
})

#: What is deliberately kept, and why.
KEPT = {
    "rate_limit_hits": "keyed by a hash of an address or username, not an account, and expires within the hour",
    "fight_events": "pushes to a fight's watchers, deleted by housekeeping; they hold no account",
    "fight_actions": "a kept fight's recorded log stays as it was (its hash chain must verify); nothing in it links to the account",
}


def _table(name: str) -> Table:
    return Base.metadata.tables[name]


def _chunks(ids: list[int]):
    for start in range(0, len(ids), CHUNK):
        yield ids[start:start + CHUNK]


async def cascade(db: AsyncSession, table: Table, ids: list[int], _path: tuple[str, ...] = ()) -> None:
    """Deletes the rows of $table with these primary keys and every row that points at them, children first (a column in ``NULLIFY`` is
    cleared instead)."""
    if not ids:
        return
    if table.name in _path:
        raise EraseError(f"the tables {' > '.join(_path + (table.name,))} point at each other")
    key = next(iter(table.primary_key.columns))
    for other in Base.metadata.tables.values():
        for column in other.columns:
            for foreign in column.foreign_keys:
                if foreign.column.table is not table or foreign.column is not key:
                    continue
                for chunk in _chunks(ids):
                    if (other.name, column.name) in NULLIFY:
                        await db.execute(update(other).where(column.in_(chunk)).values({column.name: None}))
                    else:
                        found = (await db.scalars(select(next(iter(other.primary_key.columns))).where(column.in_(chunk)))).all()
                        await cascade(db, other, list(found), _path + (table.name,))
    for chunk in _chunks(ids):
        await db.execute(delete(table).where(key.in_(chunk)))


async def _refund(db: AsyncSession, who: Erasing, escrow_id: int | None) -> None:
    """Gives a deposit that is still held back to the team that put it down (a team that is not the one being erased)."""
    if escrow_id is not None and (await db.get(Escrow, escrow_id)).state == HELD:
        try:
            await escrow_service.refund(db, who.economy, who.storage, escrow_id)
        except escrow_service.EscrowError as error:
            raise EraseError(f"deposit {escrow_id} can't go back to its team yet: {error}") from error


async def _fights(db: AsyncSession, who: Erasing) -> None:
    """A fight only the person's heroes (and monsters) were in goes with them. A fight other players were in stays, its log untouched (its
    hash chain still verifies), with the person's fighters unlinked and named "Deleted player"."""
    if not who.hero_ids:
        return
    mine = list((await db.scalars(select(FightParticipant.fight_id).where(FightParticipant.hero_id.in_(who.hero_ids)).distinct())).all())
    gone: list[int] = []
    for fight_id in mine:
        others = await db.scalar(
            select(func.count()).select_from(FightParticipant).where(
                FightParticipant.fight_id == fight_id, FightParticipant.hero_id.is_not(None), FightParticipant.hero_id.not_in(who.hero_ids)
            )
        )
        seated = await db.scalar(
            select(func.count()).select_from(MonsterSeat).where(
                MonsterSeat.fight_id == fight_id, MonsterSeat.account_id.is_not(None), MonsterSeat.account_id != who.account_id
            )
        )
        if others or seated:
            await db.execute(
                update(FightParticipant).where(FightParticipant.fight_id == fight_id, FightParticipant.hero_id.in_(who.hero_ids)).values(hero_id=None, name=DELETED)
            )
        else:
            gone.append(fight_id)
    for fight_id in gone:  # the tables that point at a fight with a plain number are cleared by hand
        for name in ("fight_events", "fight_teams", "team_tags", "team_kept", "alliance_tops", "alliance_kept", "rating_prompts"):
            table = _table(name)
            await db.execute(delete(table).where(table.c.fight_id == fight_id))
    await cascade(db, _table("fights"), gone)
    # what a kept fight recorded about the person's teams
    if who.team_ids:
        for name in ("fight_teams", "team_tags", "team_kept"):
            table = _table(name)
            await db.execute(delete(table).where(table.c.team_id.in_(who.team_ids)))
        await db.execute(delete(AllianceTop).where(AllianceTop.team_id.in_(who.team_ids)))
        await db.execute(delete(AllianceKept).where(AllianceKept.team_id.in_(who.team_ids)))
    await db.execute(update(PendingDrop).where(PendingDrop.winner_id.in_(who.hero_ids)).values(winner_id=None))


async def _alliances(db: AsyncSession, who: Erasing) -> None:
    """The commander's seat passes to the longest-standing subcommander, else (``remove_team``) the longest-standing member; the last team
    out dissolves the alliance and its treasury is paid out by the usual shares. The person's share and tax are not refunded."""
    hooks = who.alliances
    for team_id in who.team_ids:
        for row in list((await db.scalars(select(AllianceMember).where(AllianceMember.team_id == team_id))).all()):
            if row.role != hooks.commander_role:
                continue
            others = [other for other in await alliances_service.members(db, row.alliance_id) if other.team_id != team_id]
            subs = [other for other in others if hooks.tier(other.role) == SUBCOMMANDER]
            if subs:
                min(subs, key=lambda other: other.id).role = hooks.commander_role
                row.role = hooks.default_role  # (so ``remove_team`` does not pick a second commander)
        await alliances_service.remove_team(db, hooks, team_id)
    if who.team_ids:
        await db.execute(delete(AllianceInvite).where(AllianceInvite.invited_by_team_id.in_(who.team_ids)))
        await db.execute(update(Ballot).where(Ballot.opened_by_team_id.in_(who.team_ids)).values(opened_by_team_id=0))
        await db.execute(update(BallotVote).where(BallotVote.team_id.in_(who.team_ids)).values(team_id=None))
        for team_id in who.team_ids:
            await relations_service.forget(db, Ref("team", team_id))


async def _trades(db: AsyncSession, who: Erasing) -> None:
    """Open offers go, with the other side's deposit returned and the person's own simply gone; a contract the person breached pays its
    breach deposit to the other side; a parcel on its way to the person goes back to its sender, and one the person sent goes on."""
    mine = who.team_ids
    if not mine:
        return
    # listings
    for listing in list((await db.scalars(select(Listing).where(Listing.seller_team_id.in_(mine)))).all()):
        if listing.bid_team_id is not None and listing.bid_team_id not in mine:
            await _refund(db, who, listing.bid_escrow_id)
    for listing in list((await db.scalars(select(Listing).where(Listing.bid_team_id.in_(mine), Listing.seller_team_id.not_in(mine)))).all()):
        gone = listing.bid_escrow_id
        listing.bid_team_id = listing.bid_guild = listing.bid_escrow_id = None
        listing.bid_gold = listing.bid_fee = 0
        await db.flush()
        await cascade(db, _table("escrows"), [gone] if gone else [])
    await cascade(db, _table("listings"), list((await db.scalars(select(Listing.id).where(Listing.seller_team_id.in_(mine)))).all()))
    # contracts: the other side's deposits go back; the person's own are forfeited to the other side only when the person breached
    for contract in list((await db.scalars(select(Contract).where(or_(Contract.a_team_id.in_(mine), Contract.b_team_id.in_(mine))))).all()):
        a_mine = contract.a_team_id in mine
        b_mine = contract.b_team_id in mine
        other = contract.b_team_id if a_mine else contract.a_team_id
        for side, escrow_id, is_mine in (("a", contract.a_escrow_id, a_mine), ("b", contract.b_escrow_id, b_mine)):
            if escrow_id is None or (await db.get(Escrow, escrow_id)).state != HELD:
                continue
            if not is_mine:
                await _refund(db, who, escrow_id)
            elif other is not None and other not in mine and side in (contract.breached_by or ""):
                try:
                    await escrow_service.forfeit(db, who.economy, who.storage, escrow_id, other)
                except escrow_service.EscrowError as error:
                    raise EraseError(f"deposit {escrow_id} can't go to its contract's other side yet: {error}") from error
        if b_mine and not a_mine:  # the fee side a paid goes back to a
            await _refund(db, who, contract.payment_escrow_id)
    escrows = []
    for contract in list((await db.scalars(select(Contract).where(or_(Contract.a_team_id.in_(mine), Contract.b_team_id.in_(mine))))).all()):
        escrows += [each for each in (contract.a_escrow_id, contract.b_escrow_id, contract.payment_escrow_id) if each is not None]
    await cascade(db, _table("contracts"), list((await db.scalars(
        select(Contract.id).where(or_(Contract.a_team_id.in_(mine), Contract.b_team_id.in_(mine)))
    )).all()))
    # bounties
    for bounty in list((await db.scalars(select(Bounty).where(Bounty.target_team_id.in_(mine), Bounty.poster_team_id.not_in(mine)))).all()):
        await _refund(db, who, bounty.escrow_id)
    for bounty in list((await db.scalars(select(Bounty).where(Bounty.paid_to.is_not(None)))).all()):
        if any(each in mine for each in bounty.paid_to):
            bounty.paid_to = [each for each in bounty.paid_to if each not in mine]
    await cascade(db, _table("bounties"), list((await db.scalars(
        select(Bounty.id).where(or_(Bounty.poster_team_id.in_(mine), Bounty.target_team_id.in_(mine)))
    )).all()))
    await cascade(db, _table("escrows"), list(set(escrows)))
    # parcels
    for shipment in list((await db.scalars(select(Shipment).where(Shipment.to_team_id.in_(mine), Shipment.state == TRANSIT))).all()):
        if shipment.from_team_id is not None and shipment.from_team_id not in mine:
            try:
                await delivery_service.cancel(db, who.economy, who.storage, shipment.id)
            except delivery_service.DeliveryError as error:
                raise EraseError(f"parcel {shipment.id} can't go back to its sender yet: {error}") from error
    await cascade(db, _table("shipments"), list((await db.scalars(select(Shipment.id).where(Shipment.to_team_id.in_(mine)))).all()))
    # the person's own deposits that nothing else holds, and whatever else the guilds hold for them, are simply gone (the cascade of the
    # teams below deletes the escrows still pointing at them)


async def _parties(db: AsyncSession, who: Erasing) -> None:
    """A party goes on without the person's teams; one left with none is gone. A leader who goes hands the lead to the first team left."""
    if not who.team_ids:
        return
    ids = list((await db.scalars(select(PartyTeam.party_id).where(PartyTeam.team_id.in_(who.team_ids)).distinct())).all())
    for party_id in ids:
        left = list((await db.execute(
            select(PartyTeam.team_id, Team.account_id).join(Team, Team.id == PartyTeam.team_id)
            .where(PartyTeam.party_id == party_id, PartyTeam.team_id.not_in(who.team_ids)).order_by(PartyTeam.position)
        )).all())
        if not left:
            for table in ("join_offers",):
                await db.execute(delete(_table(table)).where(_table(table).c.party_id == party_id))
            await db.execute(delete(StandingStatus).where(StandingStatus.target_kind == "party", StandingStatus.target_id == party_id))
            await db.execute(delete(PartyTeam).where(PartyTeam.party_id == party_id))
            await cascade(db, _table("parties"), [party_id])
            continue
        party = await db.get(Party, party_id)
        if party.leader_account_id == who.account_id:
            party.leader_account_id = left[0].account_id
    await db.execute(delete(PartyTeam).where(PartyTeam.team_id.in_(who.team_ids)))


async def _plain(db: AsyncSession, who: Erasing) -> None:
    """Rows that name the person with a plain number, no foreign key."""
    if who.hero_ids:
        for column, name in ((TradeRecord.giver_id, "giver_name"), (TradeRecord.receiver_id, "receiver_name")):
            await db.execute(update(TradeRecord).where(column.in_(who.hero_ids)).values({column.key: 0, name: DELETED}))
        await db.execute(delete(TradeRecord).where(TradeRecord.giver_id == 0, TradeRecord.receiver_id == 0))
        await db.execute(delete(StandingStatus).where(StandingStatus.target_kind == "hero", StandingStatus.target_id.in_(who.hero_ids)))
    if who.team_ids:
        await db.execute(delete(StandingStatus).where(StandingStatus.target_kind == "team", StandingStatus.target_id.in_(who.team_ids)))
        storage = _table("storage_items")
        await db.execute(delete(storage).where(storage.c.owner_kind == "team", storage.c.owner_id.in_(who.team_ids)))
    storage = _table("storage_items")
    await db.execute(delete(storage).where(storage.c.owner_kind == "account", storage.c.owner_id == who.account_id))
    # staff ids kept as plain numbers
    await db.execute(update(_table("chat_bans")).where(_table("chat_bans").c.by_id == who.account_id).values(by_id=0))
    await db.execute(update(_table("chat_flags")).where(_table("chat_flags").c.resolved_by == who.account_id).values(resolved_by=None))
    await db.execute(update(_table("manual_quests")).where(_table("manual_quests").c.author_id == who.account_id).values(author_id=None))


async def erase(db: AsyncSession, account: Account, game=None) -> None:
    """Deletes everything held for $account (see the module's note). Raises EraseError, with nothing the caller should keep, if it can't:
    an admin account is never erased by a message alone, and a deposit or parcel that can't go back to its owner yet stops it."""
    if account.is_admin:
        raise EraseError("an admin account is not erased by a message alone")
    who = Erasing(
        account_id=account.id,
        team_ids=list((await db.scalars(select(Team.id).where(Team.account_id == account.id))).all()),
        hero_ids=list((await db.scalars(select(Hero.id).where(Hero.account_id == account.id))).all()),
        economy=game.economy if game else TeamGold(),
        storage=game.storage if game else NoStorage(),
        alliances=game.alliances if game else None,
    )
    if who.alliances is None:
        who.alliances = Alliances()
    for eraser in getattr(game, "erasers", ()):
        await eraser(db, who)
    await _fights(db, who)
    await _alliances(db, who)
    await _trades(db, who)
    await _parties(db, who)
    await _plain(db, who)
    if who.hero_ids:
        await db.execute(delete(TeamMember).where(TeamMember.hero_id.in_(who.hero_ids)))
    await cascade(db, _table("heroes"), who.hero_ids)
    await cascade(db, _table("teams"), who.team_ids)
    await cascade(db, _table("accounts"), [account.id])
    await db.flush()
    db.expunge_all()  # the rows were deleted behind the session's back: it must not hold on to them
    log.info("erased account %s: %d teams, %d heroes", account.id, len(who.team_ids), len(who.hero_ids))
