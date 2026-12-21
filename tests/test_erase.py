"""Erasing a person (``accounts.erase``): nothing is left behind, and what other players share is settled by the rules Mike approved."""

import re

import pytest

from terraforma import models  # noqa: F401  (registers every table)
from terraforma.accounts import erase
from terraforma.db.base import Base

pytestmark = pytest.mark.accounts

#: Columns that name a person with a plain number (no foreign key).
PLAIN = re.compile(r"(^|_)(account|team|hero)_id$|^(owner|giver|receiver|target)_id$|by_id$|^resolved_by$|^author_id$")


def reaching() -> set[str]:
    """Every table that points at an account, a team or a hero through a foreign key, however many tables away, or names one with a plain number."""
    tables = Base.metadata.tables
    reached = {"accounts", "teams", "heroes"}
    changed = True
    while changed:
        changed = False
        for name, table in tables.items():
            if name not in reached and any(foreign.column.table.name in reached for column in table.columns for foreign in column.foreign_keys):
                reached.add(name)
                changed = True
    for name, table in tables.items():
        if any(PLAIN.search(column.name) and not column.foreign_keys for column in table.columns):
            reached.add(name)
    return reached


def test_every_table_that_reaches_a_person_is_covered_by_the_erase():
    covered = erase.OWNED | erase.SHARED | set(erase.KEPT)
    missing = sorted(reaching() - covered)
    assert not missing, f"these tables hold rows about a person and the erase does not know them (add each to accounts.erase OWNED, SHARED or KEPT): {missing}"
    stale = sorted(covered - set(Base.metadata.tables))
    assert not stale, f"accounts.erase names tables that no longer exist: {stale}"
    assert not (erase.OWNED & erase.SHARED), "a table is either owned or shared"


# --- what is erased, and what other players keep ----------------------------------------------------------------------------------

from datetime import timedelta  # noqa: E402

from sqlalchemy import func, select  # noqa: E402

from terraforma import wallclock  # noqa: E402
from terraforma.alliances import service as alliances  # noqa: E402
from terraforma.alliances.hooks import Alliances  # noqa: E402
from terraforma.alliances.models import Alliance, AllianceMember  # noqa: E402
from terraforma.delivery import service as delivery  # noqa: E402
from terraforma.delivery.models import Shipment  # noqa: E402
from terraforma.economy import TeamGold  # noqa: E402
from terraforma.fights.models import FightParticipant, FightRecord  # noqa: E402
from terraforma.heroes.models import Hero, Team  # noqa: E402
from terraforma.marketplace import service as market  # noqa: E402
from terraforma.marketplace.hooks import Marketplace  # noqa: E402
from terraforma.marketplace.models import Listing  # noqa: E402
from terraforma.models import Account  # noqa: E402
from terraforma.guild.fees import Fees  # noqa: E402
from terraforma.parties.models import Party, PartyTeam  # noqa: E402
from terraforma.storage.hooks import NoStorage  # noqa: E402

from .test_trading import account, team_with  # noqa: E402

pytestmark = [pytest.mark.accounts, pytest.mark.anyio, pytest.mark.heroes]
ECONOMY = TeamGold()
RULES = Alliances()


async def _gold(db, team_id):
    return await db.scalar(select(Team.gold).where(Team.id == team_id))


async def _left_pointing_at(db, accounts, teams, heroes) -> dict[str, int]:
    """How many rows, table by table, still point at these accounts, teams and heroes through a foreign key."""
    roots = {"accounts": accounts, "teams": teams, "heroes": heroes}
    found = {}
    for name, table in Base.metadata.tables.items():
        for column in table.columns:
            for foreign in column.foreign_keys:
                ids = roots.get(foreign.column.table.name)
                if ids:
                    count = await db.scalar(select(func.count()).select_from(table).where(column.in_(ids)))
                    if count:
                        found[f"{name}.{column.name}"] = count
    return found


async def test_nothing_is_left_that_points_at_the_person(db):
    mike = await account(db)
    cole_owner = await account(db, "Cole")
    mine, (aria,) = await team_with(db, mike, "Vanguard", ["Aria"])
    yours, (cole,) = await team_with(db, cole_owner, "Rearguard", ["Cole"])
    await ECONOMY.credit_team(db, mine.id, 100)
    ids = ([mike.id], [mine.id], [aria.id])
    await db.commit()
    assert await erase.erase(db, mike) is None
    assert await _left_pointing_at(db, *ids) == {}
    assert await db.get(Account, mike.id) is None and await db.get(Team, mine.id) is None and await db.get(Hero, aria.id) is None
    assert await db.get(Account, cole_owner.id) is not None and await db.get(Hero, cole.id) is not None  # nobody else is touched


async def test_a_fight_other_players_were_in_stays_with_the_person_unlinked_and_a_solo_fight_goes(db):
    mike = await account(db)
    cole_owner = await account(db, "Cole")
    mine, (aria,) = await team_with(db, mike, "Vanguard", ["Aria"])
    yours, (cole,) = await team_with(db, cole_owner, "Rearguard", ["Cole"])
    shared = FightRecord(guid="s" * 32, initial_state={}, map_id=1, created_at=wallclock.now(), finished=True)
    solo = FightRecord(guid="o" * 32, initial_state={}, map_id=1, created_at=wallclock.now(), finished=True)
    db.add_all([shared, solo])
    await db.flush()
    for fight, party, character, name, hero_id, monster in ((shared, 0, 0, "Aria", aria.id, None), (shared, 0, 1, "Cole", cole.id, None), (solo, 0, 0, "Aria", aria.id, None), (solo, 1, 0, "Rat", None, "rat")):
        db.add(FightParticipant(fight_id=fight.id, party=party, group_index=0, character=character, name=name, hero_id=hero_id, monster_key=monster))
    await db.commit()
    await erase.erase(db, mike)
    names = {(row.fight_id, row.character): (row.name, row.hero_id) for row in (await db.scalars(select(FightParticipant))).all()}
    assert names == {(shared.id, 0): ("Deleted player", None), (shared.id, 1): ("Cole", cole.id)}
    assert await db.get(FightRecord, solo.id) is None and await db.get(FightRecord, shared.id) is not None


async def test_a_commander_who_goes_hands_the_alliance_to_the_longest_standing_subcommander_and_the_last_one_out_dissolves_it(db):
    mike = await account(db)
    cole_owner = await account(db, "Cole")
    dora_owner = await account(db, "Dora")
    (founder,) = [await team_with(db, mike, "Founders", ["Aria"])]
    cole_team, _ = await team_with(db, cole_owner, "Coles", ["Cole"])
    dora_team, _ = await team_with(db, dora_owner, "Doras", ["Dora"])
    alliance = await alliances.found(db, RULES, founder[0], "Iron Pact")
    for team in (cole_team, dora_team):
        await alliances.invite(db, RULES, alliance, founder[0].id, team.id)
        await alliances.accept(db, RULES, team, alliance.id)
    await alliances.appoint(db, RULES, alliance, founder[0].id, dora_team.id, RULES.subcommander_role)
    await db.commit()
    await erase.erase(db, mike)
    roles = {row.team_id: row.role for row in await alliances.members(db, alliance.id)}
    assert roles == {cole_team.id: RULES.default_role, dora_team.id: RULES.commander_role}
    # when the others go too, the alliance goes
    await erase.erase(db, cole_owner)
    await erase.erase(db, dora_owner)
    assert await db.scalar(select(func.count()).select_from(Alliance)) == 0
    assert await db.scalar(select(func.count()).select_from(AllianceMember)) == 0


async def test_a_bid_is_refunded_to_the_bidder_when_the_seller_goes_and_the_sellers_goods_vanish(db):
    from .test_marketplace import a_market

    mike, cole_owner, mine, yours, aria, cole = await a_market(db)
    listing = await market.post(db, ECONOMY, Fees(), Marketplace(), aria, "vanguard", [(0, 2)], 100, auction=True)
    await market.bid(db, ECONOMY, Fees(), Marketplace(), NoStorage(), cole, listing.id, 100, "vanguard")
    yours_id = yours.id
    assert await _gold(db, yours_id) == 100  # 200, less the bid held
    await db.commit()
    await erase.erase(db, mike)
    assert await _gold(db, yours_id) == 200
    assert await db.scalar(select(func.count()).select_from(Listing)) == 0


async def test_a_bidder_who_goes_leaves_the_auction_open_with_no_bid(db):
    from .test_marketplace import a_market

    mike, cole_owner, mine, yours, aria, cole = await a_market(db)
    listing = await market.post(db, ECONOMY, Fees(), Marketplace(), aria, "vanguard", [(0, 2)], 100, auction=True)
    await market.bid(db, ECONOMY, Fees(), Marketplace(), NoStorage(), cole, listing.id, 100, "vanguard")
    await db.commit()
    await erase.erase(db, cole_owner)
    listing = await db.get(Listing, listing.id)
    assert (listing.bid_team_id, listing.bid_gold, listing.bid_escrow_id, listing.state) == (None, 0, None, "open")


async def test_a_parcel_on_its_way_to_the_person_goes_back_and_one_they_sent_goes_on(db):
    from .test_marketplace import a_market

    mike, cole_owner, mine, yours, aria, cole = await a_market(db)
    to_cole = await delivery.send(db, ECONOMY, aria, yours.id, "vanguard", "gift", gold=30, delay=3600)
    to_mike = await delivery.send(db, ECONOMY, cole, mine.id, "vanguard", "gift", gold=20, delay=3600)
    mine_id = mine.id
    assert await _gold(db, mine_id) == 70 and await _gold(db, yours.id) == 180
    await db.commit()
    await erase.erase(db, cole_owner)
    assert await _gold(db, mine_id) == 70 + 30  # what Aria sent Cole's team went back to Aria's team
    assert await db.get(Shipment, to_cole.id) is None  # (and the parcel row went with Cole's team)
    kept = await db.get(Shipment, to_mike.id)  # what Cole sent Aria's team goes on, from nobody now
    assert kept is not None and kept.state == "transit" and kept.from_team_id is None and kept.to_team_id == mine_id


async def test_a_party_goes_on_without_the_persons_teams_and_the_lead_passes(db):
    mike = await account(db)
    cole_owner = await account(db, "Cole")
    mine, _ = await team_with(db, mike, "Vanguard", ["Aria"])
    yours, _ = await team_with(db, cole_owner, "Rearguard", ["Cole"])
    party = Party(map_id=1, x=0, y=0, leader_account_id=mike.id)
    db.add(party)
    await db.flush()
    db.add_all([PartyTeam(party_id=party.id, team_id=mine.id, position=0), PartyTeam(party_id=party.id, team_id=yours.id, position=1)])
    await db.commit()
    await erase.erase(db, mike)
    party = await db.get(Party, party.id)
    assert party.leader_account_id == cole_owner.id
    assert [row.team_id for row in (await db.scalars(select(PartyTeam))).all()] == [yours.id]
    await erase.erase(db, cole_owner)
    assert await db.scalar(select(func.count()).select_from(Party)) == 0


async def test_a_games_own_eraser_runs_first_and_an_admin_is_refused(db):
    mike = await account(db)
    team, _ = await team_with(db, mike, "Vanguard", ["Aria"])
    seen = []

    async def eraser(session, erasing):
        seen.append((erasing.account_id, erasing.team_ids, await session.get(Team, erasing.team_ids[0]) is not None))

    class Game:
        economy = ECONOMY
        storage = NoStorage()
        alliances = RULES
        erasers = (eraser,)

    await erase.erase(db, mike, Game())
    assert seen == [(mike.id, [team.id], True)]
    other = await account(db, "Root")
    other.is_admin = True
    with pytest.raises(erase.EraseError, match="admin"):
        await erase.erase(db, other)
    assert await db.get(Account, other.id) is not None


from .test_contracts import clock  # noqa: E402,F401


async def test_a_contracts_other_side_gets_its_deposit_back_and_a_breaching_side_forfeits_to_it(clock, db):
    from .test_contracts import FEES, PACTS, offered, two_sides
    from terraforma.contracts import service as contracts
    from terraforma.contracts.models import Contract
    from terraforma.escrow.models import Escrow

    a, b, aria, cole = await two_sides(db)
    a_id, b_id = a.id, b.id
    await offered(db, aria, b)
    assert await _gold(db, a_id) == 1000 - 10 - 250
    await db.commit()
    owner_b = (await db.get(Team, b_id)).account_id
    await erase.erase(db, await db.get(Account, owner_b))  # the side that was asked goes: side a's deposit comes back, the offer is gone
    assert await _gold(db, a_id) == 1000 - 10  # (the fee is the guild's)
    assert await db.scalar(select(func.count()).select_from(Contract)) == 0
    # a contract the leaving side breached pays its deposit to the other side
    c, d, cora, dan = await two_sides_again(db)
    contract = await offered(db, cora, d)
    contract = await contracts.accept(db, ECONOMY, FEES, PACTS, dan, contract.id)
    contract.breached_by = "b"
    c_id, d_id = c.id, d.id
    before = await _gold(db, c_id)
    await db.commit()
    await erase.erase(db, await db.get(Account, (await db.get(Team, d_id)).account_id))
    assert await _gold(db, c_id) == before + 250 + 325  # its own deposit back, and the leaver's
    assert await db.scalar(select(func.count()).select_from(Contract)) == 0


async def two_sides_again(db):
    owner = await account(db, "Cora")
    other = await account(db, "Dan")
    c, (cora,) = await team_with(db, owner, "Cs", ["Cora"])
    d, (dan,) = await team_with(db, other, "Ds", ["Dan"])
    await ECONOMY.credit_team(db, c.id, 1000)
    await ECONOMY.credit_team(db, d.id, 1000)
    return c, d, cora, dan
