from dataclasses import dataclass
from enum import Enum
import re

# Text constants
adv_text = ""  # Placeholder for advertisement text, used in miniapps_tools.py


class MTLChats:
    System = 0  # системный "чат" хранение всего подряд
    Poll = 1  # под опросы
    MTLA_Poll = -1  # под опросы MTLA
    Employment = -1001424237819  # чат поиска работы
    TestGroup = -1001767165598  # тестовая группа
    SignGroup = -1001239694752  # подписанты
    GuarantorGroup = -1001169382324  # Guarantors EURMTL
    DistributedGroup = -1001798357244  # distributed government
    ShareholderGroup = -1001269297637
    GroupAnonymousBot = 1087968824  # анонимный админ
    Channel_Bot = 136817688  # от всех каналов приходит с этим ID
    Telegram_Repost_Bot = 777000  # репост из канала в чат
    FARMGroup = -1001876391583
    LandLordGroup = -1001757912662
    SignGroupForChanel = -1001784614029
    USDMMGroup = -1001800264199
    ITolstov = 84131737
    Any = 191153115
    FCMGroup = -1001637378851
    MMWBGroup = -1001729647273
    FinGroup = -1001941169217
    EURMTLClubGroup = -1001707489173
    MonteliberoChanel = -1001009485608
    HelperChat = -1001466779498
    SpamGroup = -1002007280572
    CyberGroup = -1002079305671
    MTLAGroup = -1001892843127
    MTLAAgoraGroup = -1002032873651
    ClubFMCGroup = -1001777233595
    SerpicaGroup = -1001589557564
    BotsChanel = -1002263825546
    MTLIDGroup = -1001713504799  # MTL ID Group
    MTLACouncilChannel = -1002042260878  # канал совета МТЛА (Council Announcements)
    MTLASec = -1002162253077  # MTLA secr


class BotValueTypes(Enum):
    PinnedUrl = 1
    LastFondTransaction = 2
    LastDebtTransaction = 3
    PinnedId = 4
    LastEurTransaction = 5
    LastRectTransaction = 6
    LastMTLTransaction = 7
    LastMTLandTransaction = 8
    LastFarmTransaction = 9
    LastFCMTransaction = 10
    LastLedger = 11
    LastMMWBTransaction = 12
    LastUSDMFundTransaction = 13
    LastFINFundTransaction = 14
    SkynetAdmins = 15
    Votes = 16
    All = 17
    AutoAll = 18
    DeleteIncome = 19
    WelcomeMessage = 20
    WelcomeButton = 21
    ReplyOnly = 22
    Captcha = 23
    StopExchange = 24
    LastTFMFundTransaction = 25
    Listen = 26
    FullData = 27
    NoFirstLink = 28
    Admins = 29
    AlertMe = 30
    Sync = 31
    SkynetImg = 32
    NeedDecode = 33
    SaveLastMessageDate = 34
    LastMTLATransaction = 35
    NotifyJoin = 36
    NotifyMessage = 37
    JoinRequestCaptcha = 38
    FirstVote = 39
    LastTransaction = 40
    Moderate = 41
    TopicAdmins = 42
    TopicMutes = 43
    EntryChannel = 44
    Inaccessible = 45
    ChannelLinks = 46
    Selfmod = 47
    SelfmodActiveVotes = 48
    SelfmodWarnings = 49


# --- External agents (Harness) ---

#: Names the general Skynet answers to; no agent may take or extend them.
SKYNET_NAMES: tuple[str, ...] = ("skynet", "скайнет", "skynet4", "скайнет4")

#: Marker owner of the general Skynet dialogue; reserved, no agent may use it.
SKYNET_OWNER = "skynet"

_OWNER_PATTERN = re.compile(r"[a-z0-9_-]+")


@dataclass(frozen=True)
class Agent:
    """A Harness agent: how it is addressed, where it is allowed and where its API lives."""

    # Invocation word at the start of a message, matched case-insensitively.
    name: str
    # ASCII id: the marker owner of its published messages and the "agent" field of the API.
    owner: str
    # Group chats where it may be addressed and where it may publish.
    chat_ids: tuple[int, ...]
    # Harness base url; several agents may share one.
    url: str


AGENTS: tuple[Agent, ...] = (
    Agent(
        name="Ася",
        owner="asya",
        chat_ids=(
            MTLChats.MTLASec,
            MTLChats.TestGroup,
        ),
        url="http://skynet_agents:8090",
    ),
    Agent(name="Вася", owner="vasya", chat_ids=(MTLChats.TestGroup,), url="http://skynet_agents:8090"),
    Agent(
        name="Лета", owner="leta", chat_ids=(MTLChats.USDMMGroup, MTLChats.TestGroup), url="http://skynet_agents:8090"
    ),
)


def validate_agents(agents: tuple[Agent, ...]) -> None:
    """Fail fast on an agent list that would make routing ambiguous."""
    owners: set[str] = set()
    names_by_chat: dict[int, set[str]] = {}
    for agent in agents:
        owner = agent.owner
        if not _OWNER_PATTERN.fullmatch(owner) or owner == SKYNET_OWNER:
            raise ValueError(f"agent owner must be [a-z0-9_-]+ other than {SKYNET_OWNER!r}: {owner!r}")
        if owner in owners:
            raise ValueError(f"duplicate agent owner: {owner!r}")
        owners.add(owner)
        name = agent.name.casefold()
        if not name or not agent.chat_ids or not agent.url:
            raise ValueError(f"agent {owner!r} needs a name, chat ids and a url")
        if any(name.startswith(reserved) or reserved.startswith(name) for reserved in SKYNET_NAMES):
            raise ValueError(f"agent name {agent.name!r} clashes with a Skynet name")
        for chat_id in agent.chat_ids:
            names = names_by_chat.setdefault(chat_id, set())
            if name in names:
                raise ValueError(f"two agents named {agent.name!r} in chat {chat_id}")
            names.add(name)


validate_agents(AGENTS)
