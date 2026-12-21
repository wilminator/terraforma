"""What a game hands the engine. The engine never imports a game; a game builds the app with itself.

    from terraforma.app import create_app
    from terraforma.game import Game

    game = Game(name="Vanguard Tavern")
    app = create_app(settings, game)
"""

from dataclasses import dataclass, field
from pathlib import Path

from .accounts.hooks import SignIn
from .addons import AddOn
from .disuse.hooks import Disuse
from .economy import Economy, TeamGold
from .fights.rules import Rules
from .gamestate.document import Section
from .alliances.hooks import Alliances
from .relations.hooks import Relations
from .chat.hooks import Chat
from .voice.hooks import Voice
from .pvp.hooks import PvpZones
from .market.hooks import Market
from .contracts.terms import StandardTerms
from .contracts.hooks import Contracts
from .guild.fees import Fees
from .marketplace.hooks import Marketplace
from .realms.hooks import Realms
from .guild.hooks import Guild
from .quests.hooks import ManualQuests, Needs, RotatingQuests, WeeklyQuests
from .heroes.hooks import Roster, Start
from .storage.hooks import NoStorage, Storage
from .npcs.hooks import Npcs
from .npcs.inn import Inn
from .reach.hooks import Reach
from .towns.hooks import Towns


@dataclass(frozen=True)
class Game:
    name: str
    # The game's seed data (JSON) and assets, when it has them.
    seed_dir: Path | None = None
    assets_dir: Path | None = None
    # The game's browser code: a folder served at /game/, the ES modules in it the page imports (each default export is called
    # with the shell) and the stylesheets it loads, in order (see README, "The browser client").
    client_dir: Path | None = None
    client_modules: tuple[str, ...] = ()
    client_styles: tuple[str, ...] = ()
    # The add-ons this game supports (see README, "Add-ons"). The operator picks which to use in settings.toml (``addons``); none is
    # used unless listed there.
    addons: tuple[AddOn, ...] = ()
    # How fights are played: the stats, the resources and every formula. Override Rules to change them (also ``Rules.screen_name``, the
    # check of the names players type; see README, "Screening names").
    rules: Rules = field(default_factory=Rules)
    # Where gold lives and how it moves (on the team, DragonStar's way, unless the game says otherwise).
    economy: Economy = field(default_factory=TeamGold)
    # How teams feel about each other: the scale's bands, who may form a relationship, and every change to one.
    relations: Relations = field(default_factory=Relations)
    # Who may chat where, what may be said, and the reasons for flagging a message; a game adds its own kinds of channel here.
    chat: Chat = field(default_factory=Chat)
    # Which chat channels get a voice room, when the settings turn voice on (Discord), and what the rooms are called.
    voice: Voice = field(default_factory=Voice)
    # What roles an alliance of teams has, what each may do, and who may found or join one.
    alliances: Alliances = field(default_factory=Alliances)
    # Which places are towns (where a party comes apart into its teams and is put back together), and how its teams group.
    towns: Towns = field(default_factory=Towns)
    # Where a party may pick a fight with another party (nowhere, by default); see ``Rules.may_start_pvp`` for the range window.
    pvp: PvpZones = field(default_factory=PvpZones)
    # What a game does with the dialog tags the engine leaves to it (heal, a shop...).
    npcs: Npcs = field(default_factory=Npcs)
    # Who a hero can reach for an action (talk, invite, open, search, fight, help) from where they stand: one rule for NPCs, one for parties.
    reach: Reach = field(default_factory=Reach)
    market: Market = field(default_factory=Market)
    inn: Inn = field(default_factory=Inn)
    guild: Guild = field(default_factory=Guild)
    # The weekly quest each team is offered: how strong the team is, how hard its quest should be, and how a quest is made up.
    weekly_quests: WeeklyQuests = field(default_factory=WeeklyQuests)
    # The rotating quests (a slot's quest changes after a random while): how one is made up when no template fits, and what failing costs.
    rotating_quests: RotatingQuests = field(default_factory=RotatingQuests)
    # The events an admin writes by hand (a competition, a tournament): who may enter, and what failing costs.
    manual_quests: ManualQuests = field(default_factory=ManualQuests)
    # The scene a hero goes through when its player signs in and it holds something an admin has made *disused* (see README, "Add-ons"): the dialog
    # that tells them, and the jobs a hero may take instead. A black screen and a dream, by default.
    disuse: Disuse = field(default_factory=Disuse)
    # The parts of the settings document an admin plans and commits (``gamestate.Section``: its empty value and its checks). None, by default.
    state_sections: tuple[Section, ...] = ()
    # Which kinds of contract term exist, what each is worth and how it is judged, plus the minimum escrow and the fee (``contracts.hooks``). The engine's standard terms, a truce and a parcel, by default (``contracts.terms``).
    contracts: Contracts = field(default_factory=StandardTerms)
    # The quests the world needs: which bands of party strength should always have one, and how a boss is picked and approved
    # (none, by default: nothing is made unless the game lists bands).
    needs: Needs = field(default_factory=Needs)
    # What may change about the heroes of a saved team: removing, replacing and moving them (refused by default; a game may sell it).
    roster: Roster = field(default_factory=Roster)
    # Whether teams (or accounts) keep items in storage beside the heroes' packs, how much, and when it may be used (none, by default).
    storage: Storage = field(default_factory=NoStorage)
    # What a guild charges a team for its services: the base price to everyone, by default (``guild.fees``).
    fees: Fees = field(default_factory=Fees)
    # How a realm's strength moves with the world clock, and when a settlement falls or is founded (``realms.hooks``): never, by default.
    realms: Realms = field(default_factory=Realms)
    # How long a marketplace listing lasts, what posting one costs and what getting a purchase to the buyer's guild costs (``marketplace.hooks``).
    marketplace: Marketplace = field(default_factory=Marketplace)
    # Two things about logging in: how long a browser that proved a second factor may skip it, and the note a player with a single
    # second factor sees (see accounts.hooks).
    sign_in: SignIn = field(default_factory=SignIn)
    # Where a new team starts: the engine's hub, unless the game offers places to pick from (the capitals).
    start: Start = field(default_factory=Start)
    # Deleting a person's data: when the sign-in provider says a person deleted their account, the engine erases everything it holds for them
    # (``accounts.erase``). A game that keeps its own rows about a person lists an eraser here for each kind: an async function
    # ``(session, erasing)`` that deletes them, where ``erasing`` (``accounts.erase.Erasing``) has the ``account_id``, ``team_ids`` and ``hero_ids``
    # being erased. They run first, while the teams and heroes are still there. A game that stores account data and lists none leaves it behind.
    erasers: tuple = ()
