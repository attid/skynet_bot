"""The agents of Harness as Skynet keeps them in memory: read from Grist, replaced as a whole.

Contract: ``docs/contracts/skynet-agent-api.md``. The list lives in the Grist table
``MTLGrist.AGENTS`` (owner, name, chat_ids, channel_ids, enabled); the Harness url is
one for all the agents and comes from the settings. Skynet reads the table at start
and by ``/reload`` of a Skynet admin. A list that is invalid as a whole, or a Grist
that cannot be read, leaves the list in force untouched: the agents keep answering
as before until the table is fixed.
"""

import asyncio
import re
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from typing import Any, Protocol

from loguru import logger

from other.config_reader import config
from other.constants import Agent, validate_agents
from other.grist_tools import MTLGrist

_ID = re.compile(r"-?\d+")
_SEPARATORS = re.compile(r"[,;\s]+")
#: What a text cell may hold instead of ``true``.
_TRUE = {"true", "1", "yes", "on"}
#: How many times Grist is tried at start, and how long the attempts are apart.
START_ATTEMPTS = 3
START_PAUSE_SECONDS = 10.0


class AgentGristProtocol(Protocol):
    async def fetch_data(self, table: Any, filter_dict: Any = None) -> list[dict[str, Any]]: ...


class _NoSource:
    """A registry with nothing to reload from: its list is set once, in code."""

    async def fetch_data(self, table: Any, filter_dict: Any = None) -> list[dict[str, Any]]:
        raise RuntimeError("this registry has no table to reload from")


@dataclass(frozen=True)
class ReloadResult:
    """What a reload did. ``ok`` says whether the list in force was replaced by the table."""

    ok: bool
    #: The list in force after the reload: the new one, or the old one when nothing was replaced.
    agents: tuple[Agent, ...]
    #: Rows left out of a list that was accepted, each with its reason.
    skipped: tuple[str, ...]
    #: Why nothing was replaced: Grist could not be read, or the list is invalid as a whole.
    error: str | None = None
    #: Grist itself could not be read: worth another try, unlike a table that needs a person.
    unreadable: bool = False


def _text(value: Any) -> str:
    return str(value).strip() if value is not None else ""


def _flag(value: Any) -> bool:
    if isinstance(value, str):
        return value.strip().lower() in _TRUE
    return bool(value)


def _ids(value: Any) -> list[int] | None:
    """The chat ids of a cell: integers apart by commas, semicolons or spaces. ``None`` when one is not an id."""
    if value is None or value == "":
        return []
    items = value if isinstance(value, (list, tuple)) else _SEPARATORS.split(str(value).strip())
    out: list[int] = []
    for item in items:
        text = str(item).strip()
        if not _ID.fullmatch(text):
            return None
        out.append(int(text))
    return out


def agent_from_row(row: dict[str, Any], url: str) -> tuple[Agent | None, str | None]:
    """The agent of one row of the table, or the reason the row cannot be one."""
    owner = _text(row.get("owner"))
    if not owner:
        return None, f"row {row.get('id')}: no owner"
    name = _text(row.get("name"))
    if not name:
        return None, f"{owner}: no name"
    chat_ids = _ids(row.get("chat_ids"))
    if chat_ids is None:
        return None, f"{owner}: chat_ids holds something that is not an id"
    if not chat_ids:
        return None, f"{owner}: no chat ids"
    channel_ids = _ids(row.get("channel_ids"))
    if channel_ids is None:
        return None, f"{owner}: channel_ids holds something that is not an id"
    return Agent(name=name, owner=owner, chat_ids=tuple(chat_ids), url=url, channel_ids=tuple(channel_ids)), None


def agents_from_rows(rows: list[dict[str, Any]], url: str) -> tuple[list[Agent], list[str]]:
    """The enabled agents of the table rows, and the rows left out with their reasons."""
    agents: list[Agent] = []
    skipped: list[str] = []
    for row in rows:
        if not _flag(row.get("enabled")):
            continue
        agent, problem = agent_from_row(row, url)
        if agent is None:
            skipped.append(problem or "")
        else:
            agents.append(agent)
    return agents, skipped


class AgentRegistry:
    """The agents in force: addressed by name in their groups, found by owner in the API."""

    def __init__(self, grist: AgentGristProtocol | None = None, url: str | None = None) -> None:
        if grist is None:
            from services.external_services import GristService

            grist = GristService()
        self._grist = grist
        self._url = config.agents_url if url is None else url
        self._agents: tuple[Agent, ...] = ()
        self._by_owner: dict[str, Agent] = {}
        self._chats: frozenset[int] = frozenset()

    @classmethod
    def fixed(cls, agents: tuple[Agent, ...]) -> "AgentRegistry":
        """A registry whose list is given as is, with nothing to reload from: tests and one-off runs."""
        registry = cls(grist=_NoSource(), url="")
        registry.replace(agents)
        return registry

    def agents(self) -> tuple[Agent, ...]:
        return self._agents

    def by_owner(self, owner: str | None) -> Agent | None:
        return self._by_owner.get(owner) if isinstance(owner, str) else None

    def archived_chats(self) -> frozenset[int]:
        """The groups served by agents: one archive per chat, however many agents it has."""
        return self._chats

    async def reload(self) -> ReloadResult:
        """Read the table and replace the list in force when it is valid as a whole; otherwise keep it.

        A row that cannot be an agent is left out, and told of; a list that would make
        routing ambiguous (a name twice in one chat, an owner twice) is rejected whole.
        """
        try:
            rows = await self._grist.fetch_data(MTLGrist.AGENTS)
        except Exception as exc:
            logger.warning("agents: Grist is not read, the list in force stays: {}", type(exc).__name__)
            return ReloadResult(
                ok=False, agents=self._agents, skipped=(), error=f"Grist: {type(exc).__name__}", unreadable=True
            )
        agents, skipped = agents_from_rows(rows, self._url)
        try:
            validate_agents(tuple(agents))
        except ValueError as exc:
            logger.error("agents: the table is rejected as a whole, the list in force stays: {}", exc)
            return ReloadResult(ok=False, agents=self._agents, skipped=tuple(skipped), error=str(exc))
        for problem in skipped:
            logger.warning("agents: a row of the table is left out: {}", problem)
        self.replace(tuple(agents))
        logger.info("agents loaded: {}, {} left out", len(agents), len(skipped))
        return ReloadResult(ok=True, agents=self._agents, skipped=tuple(skipped))

    def replace(self, agents: tuple[Agent, ...]) -> None:
        """Make this the list in force, as it is: no table is read and nothing is validated."""
        self._agents = agents
        self._by_owner = {agent.owner: agent for agent in agents}
        self._chats = frozenset(chat_id for agent in agents for chat_id in agent.chat_ids)


async def load_with_retries(
    registry: AgentRegistry,
    *,
    attempts: int = START_ATTEMPTS,
    pause: float = START_PAUSE_SECONDS,
    sleep: Callable[[float], Awaitable[None]] = asyncio.sleep,
) -> tuple[ReloadResult, int]:
    """Read the agents, trying again while Grist itself is unreachable.

    A table that is rejected as it stands is not tried again: it needs a person, not
    time. Returns the last result and how many attempts it took.
    """
    result = await registry.reload()
    attempt = 1
    while not result.ok and result.unreadable and attempt < attempts:
        attempt += 1
        await sleep(pause)
        result = await registry.reload()
    return result, attempt
