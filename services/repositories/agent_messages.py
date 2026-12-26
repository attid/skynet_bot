class AgentMessagesRepositoryAdapter:
    """AsyncSessionPool-backed adapter for the archive of the agent groups."""

    def __init__(self, async_session_pool):
        self._async_session_pool = async_session_pool

    async def upsert(self, record):
        """Store one message version in a short transaction of its own."""
        from db.repositories import AgentMessagesRepository

        async with self._async_session_pool() as session:
            await AgentMessagesRepository(session).async_upsert(record)
            await session.commit()

    async def list_messages(self, chat_id, query):
        """Read one page of the chat's history; nothing is written."""
        from db.repositories import AgentMessagesRepository

        async with self._async_session_pool() as session:
            return await AgentMessagesRepository(session).async_list(chat_id, query)
