"""The schema is brought to head on every start: ``start.apply_db_migrations``.

The unit tests drive the function with a scripted alembic and a fake lock
connection. The integration test needs a real PostgreSQL and runs when
``SKYNET_TEST_DATABASE_URL`` points at it: a fresh database is created for the run.
"""

import asyncio
import os
import uuid

import pytest

import start
from alembic import command

HEAD = "a15c6868b362"
PROD_BEFORE = "fdbd5d0bbfcb"  # what production held when the archive table was found missing


class FakeLockConnection:
    """The connection that holds the advisory lock: it remembers what was asked of it."""

    def __init__(self):
        self.statements: list[tuple[str, object]] = []

    async def execute(self, statement, params=None):
        self.statements.append((str(statement), params))

    async def __aenter__(self):
        return self

    async def __aexit__(self, *args):
        return False


class FakeEngine:
    def __init__(self):
        self.connection = FakeLockConnection()

    def connect(self):
        return self.connection


@pytest.fixture
def scripted(monkeypatch):
    """A database whose revision only this test changes, and the alembic calls it receives."""
    state = {"revision": PROD_BEFORE, "upgrades": []}
    engine = FakeEngine()
    monkeypatch.setattr(start, "async_engine", engine)

    def upgrade(config, target):
        state["upgrades"].append((state["revision"], target))
        if state.get("fail"):
            raise RuntimeError("relation already exists")
        state["revision"] = target if target != "head" else HEAD

    def current(config):
        config.print_stdout(f"{state['revision']} (head)")

    monkeypatch.setattr(command, "upgrade", upgrade)
    monkeypatch.setattr(command, "current", current)
    return state, engine


async def test_start_applies_the_pending_migrations(scripted):
    state, engine = scripted

    reached = await start.apply_db_migrations()

    assert reached == HEAD
    assert state["upgrades"] == [(PROD_BEFORE, "head")]
    # The lock is taken before alembic runs and released afterwards, with the wait timeout in between
    statements = [statement.split()[0].lower() for statement, _ in engine.connection.statements]
    assert statements == ["select", "select", "reset", "select"]
    assert ("SELECT pg_advisory_lock(:key)", {"key": start.MIGRATION_LOCK_ID}) in engine.connection.statements


async def test_a_schema_at_head_is_still_checked_on_every_start(scripted):
    state, engine = scripted
    state["revision"] = HEAD

    reached = await start.apply_db_migrations()

    assert reached == HEAD
    assert state["upgrades"] == [(HEAD, "head")]  # alembic is asked every time; it has nothing to do
    assert start._pending_revisions(start._alembic_config(), HEAD) == []


async def test_a_failed_migration_stops_the_bot_and_frees_the_lock(scripted):
    state, engine = scripted
    state["fail"] = True

    with pytest.raises(RuntimeError):
        await start.apply_db_migrations()

    statements = [statement.split()[0].lower() for statement, _ in engine.connection.statements]
    assert statements == ["select", "select", "reset", "select"]  # pg_advisory_unlock came all the same


def test_the_revisions_a_start_would_apply():
    config = start._alembic_config()

    assert start._pending_revisions(config, PROD_BEFORE) == [HEAD]
    everything = start._pending_revisions(config, "empty")
    assert everything[-1] == HEAD and PROD_BEFORE in everything and len(everything) >= 4


# === A real PostgreSQL ===


def _plain(url):
    return url.replace("postgresql+asyncpg://", "postgresql://")


@pytest.mark.skipif(
    not os.environ.get("SKYNET_TEST_DATABASE_URL"), reason="needs a PostgreSQL: set SKYNET_TEST_DATABASE_URL"
)
async def test_startup_brings_a_real_database_from_the_production_state_to_head(monkeypatch):
    """What production went through: everything applied but the archive migration, then the bot starts."""
    import asyncpg
    from sqlalchemy import text
    from sqlalchemy.ext.asyncio import create_async_engine

    given = os.environ["SKYNET_TEST_DATABASE_URL"]
    admin_url, name = _plain(given).rsplit("/", 1)[0], "skynet_migrations_" + uuid.uuid4().hex[:8]
    admin = await asyncpg.connect(admin_url + "/postgres")
    await admin.execute(f'CREATE DATABASE "{name}"')
    try:
        monkeypatch.setenv("POSTGRES_URL", f"{admin_url}/{name}")
        command.upgrade(start._alembic_config(), PROD_BEFORE)  # the state before the hotfix image
        engine = create_async_engine(f"{admin_url.replace('postgresql://', 'postgresql+asyncpg://')}/{name}")
        try:
            monkeypatch.setattr(start, "async_engine", engine)

            # Two replicas starting at once take turns on the lock: both finish, the migration runs once
            assert await asyncio.gather(*(start.apply_db_migrations() for _ in range(2))) == [HEAD, HEAD]

            async with engine.connect() as connection:
                asserted = await connection.scalar(text("select to_regclass('agent_messages')"))
                assert asserted == "agent_messages"
                assert await connection.scalar(text("select version_num from alembic_version")) == HEAD
            assert start._pending_revisions(start._alembic_config(), HEAD) == []

            # The next start has nothing left to do and says so
            assert await start.apply_db_migrations() == HEAD
        finally:
            await engine.dispose()
    finally:
        await admin.execute(
            f"SELECT pg_terminate_backend(pid) FROM pg_stat_activity WHERE datname = '{name}' AND pid <> pg_backend_pid()"
        )
        await admin.execute(f'DROP DATABASE "{name}"')
        await admin.close()
