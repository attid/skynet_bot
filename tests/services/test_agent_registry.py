"""The agents in force: ``services/agent_registry.py``.

Grist is the local mock server: the ``AGENTS`` table is seeded as records, and the
registry reads them the way the production one does, through ``GristService``.
"""

import pytest

from other.config_reader import config
from other.constants import Agent, validate_agents
from other.grist_tools import MTLGrist
from services.agent_registry import AgentRegistry, agent_from_row, load_with_retries
from services.external_services import GristService

URL = "http://harness:8000"
GROUP = -1001800264199
OTHER = -1001767165598
CHANNEL = -1001009485608


@pytest.fixture
def grist_table(monkeypatch, grist_server_config):
    """Point the agents table at the local mock Grist server."""
    monkeypatch.setattr(MTLGrist.AGENTS, "base_url", f"{grist_server_config['url']}/api/docs")


@pytest.fixture(autouse=True)
async def reset_grist_session():
    """The shared Grist HTTP session belongs to one event loop: drop it around tests."""
    from other.grist_tools import grist_session_manager

    await grist_session_manager.close()
    yield
    await grist_session_manager.close()


def seed(mock_grist, rows):
    """Replace what the table holds; the mock server only appends."""
    mock_grist.records.pop(MTLGrist.AGENTS.table_name, None)
    mock_grist.add_records(
        MTLGrist.AGENTS.table_name, [{"id": number, "fields": fields} for number, fields in enumerate(rows, 1)]
    )


def row(owner="vasya", **fields):
    """A row of the table as Grist gives it."""
    return {"owner": owner, "name": "Вася", "chat_ids": str(GROUP), "channel_ids": "", "enabled": True, **fields}


def make_registry(grist=None):
    return AgentRegistry(grist or GristService(), url=URL)


class BrokenGrist:
    async def fetch_data(self, table, filter_dict=None):
        raise RuntimeError("Grist is gone")


async def test_the_rows_become_the_agents_in_force(mock_grist, grist_table):
    seed(
        mock_grist,
        [
            row("vasya"),
            row("asya", name="Ася", chat_ids=f"{GROUP}, {OTHER}", channel_ids=str(CHANNEL)),
            row("leta", name="Лета", enabled=False),
            row("petr", name="Пётр", enabled=0),
        ],
    )
    registry = make_registry()

    result = await registry.reload()

    assert result.ok and result.error is None and result.skipped == ()
    vasya, asya = registry.agents()
    assert vasya == Agent(name="Вася", owner="vasya", chat_ids=(GROUP,), url=URL)
    assert asya.chat_ids == (GROUP, OTHER) and asya.channel_ids == (CHANNEL,)
    assert registry.by_owner("asya") is asya and registry.by_owner("leta") is None
    assert registry.by_owner(None) is None and registry.by_owner(42) is None
    assert registry.archived_chats() == frozenset({GROUP, OTHER})  # channels are no archive
    assert mock_grist.requests == [{"table": MTLGrist.AGENTS.table_name, "method": "GET", "filter": None}]


async def test_the_url_comes_from_the_settings(mock_grist, grist_table, monkeypatch):
    monkeypatch.setattr(config, "agents_url", "http://harness:9999")
    seed(mock_grist, [row("vasya")])

    registry = AgentRegistry(GristService())
    await registry.reload()

    assert registry.agents()[0].url == "http://harness:9999"


@pytest.mark.parametrize(
    ("fields", "reason"),
    [
        ({"owner": ""}, "row 1: no owner"),
        ({"owner": None}, "row 1: no owner"),
        ({"name": " "}, "vasya: no name"),
        ({"chat_ids": ""}, "vasya: no chat ids"),
        ({"chat_ids": None}, "vasya: no chat ids"),
        ({"chat_ids": f"{GROUP}, soon"}, "vasya: chat_ids holds something that is not an id"),
        ({"channel_ids": "channel"}, "vasya: channel_ids holds something that is not an id"),
    ],
)
def test_a_row_that_cannot_be_an_agent_names_its_reason(fields, reason):
    agent, problem = agent_from_row({**row(**fields), "id": 1}, URL)

    assert agent is None and problem == reason


async def test_a_broken_row_is_left_out_and_the_rest_is_in_force(mock_grist, grist_table):
    seed(mock_grist, [row("vasya"), row("petr", name="Пётр", chat_ids="nope")])

    result = await make_registry().reload()

    assert result.ok
    assert [agent.owner for agent in result.agents] == ["vasya"]
    assert result.skipped == ("petr: chat_ids holds something that is not an id",)


async def test_a_list_that_makes_routing_ambiguous_is_rejected_whole(mock_grist, grist_table):
    seed(mock_grist, [row("vasya")])
    registry = make_registry()
    await registry.reload()

    seed(mock_grist, [row("vasya"), row("vasya2", chat_ids=f"{GROUP}, {OTHER}")])  # a second «Вася» in the group

    result = await registry.reload()

    assert not result.ok and result.unreadable is False
    assert "two agents named" in result.error
    assert [agent.owner for agent in registry.agents()] == ["vasya"]  # the list in force is untouched


async def test_an_unreadable_grist_keeps_the_list_in_force(mock_grist, grist_table):
    seed(mock_grist, [row("vasya"), row("asya", name="Ася", chat_ids=str(OTHER))])
    registry = make_registry()
    await registry.reload()

    registry._grist = BrokenGrist()
    result = await registry.reload()

    assert not result.ok and result.unreadable is True and result.error == "Grist: RuntimeError"
    assert [agent.owner for agent in registry.agents()] == ["vasya", "asya"]


async def test_a_fixed_registry_holds_its_list_and_has_nothing_to_reload_from():
    vasya = Agent(name="Вася", owner="vasya", chat_ids=(GROUP,), url=URL)
    registry = AgentRegistry.fixed((vasya,))

    assert registry.agents() == (vasya,) and registry.archived_chats() == frozenset({GROUP})
    result = await registry.reload()
    assert not result.ok and result.unreadable is True
    assert registry.agents() == (vasya,)

    registry.replace(())
    assert registry.agents() == () and registry.archived_chats() == frozenset()


async def test_start_tries_an_unreachable_grist_again_but_not_a_rejected_table(mock_grist, grist_table):
    registry = make_registry(BrokenGrist())
    pauses = []

    async def sleep(seconds):
        pauses.append(seconds)

    result, attempts = await load_with_retries(registry, sleep=sleep)

    assert not result.ok and attempts == 3 and pauses == [10.0, 10.0]

    seed(mock_grist, [row("vasya"), row("vasya2")])  # one name twice in one chat
    registry = make_registry()
    result, attempts = await load_with_retries(registry, sleep=sleep)

    assert not result.ok and attempts == 1 and pauses == [10.0, 10.0]

    seed(mock_grist, [row("vasya")])
    result, attempts = await load_with_retries(registry, sleep=sleep)

    assert result.ok and attempts == 1


def test_an_agent_may_not_list_a_chat_as_both_a_group_and_a_channel():
    with pytest.raises(ValueError, match="both a group and a channel"):
        validate_agents((Agent(name="Вася", owner="vasya", chat_ids=(GROUP,), url=URL, channel_ids=(GROUP,)),))
