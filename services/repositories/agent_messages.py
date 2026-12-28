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

    async def insert_if_absent(self, record):
        """Store a message only when it is not archived yet; True when it was stored."""
        from db.repositories import AgentMessagesRepository

        async with self._async_session_pool() as session:
            stored = await AgentMessagesRepository(session).async_insert_if_absent(record)
            await session.commit()
            return stored

    async def find_message(self, chat_id, message_id):
        """One archived message by its key, or ``None`` when the archive lacks it; nothing is written."""
        from db.repositories import AgentMessagesRepository

        async with self._async_session_pool() as session:
            return await AgentMessagesRepository(session).async_find_message(chat_id, message_id)

    async def find_file(self, chat_id, file_id):
        """The earliest archived message of the chat that carries the file, or ``None``."""
        from db.repositories import AgentMessagesRepository

        async with self._async_session_pool() as session:
            return await AgentMessagesRepository(session).async_find_file(chat_id, file_id)

    async def find_file_by_unique_id(self, chat_id, file_unique_id):
        """The earliest archived message of the chat that carries the file by its unique id, or ``None``."""
        from db.repositories import AgentMessagesRepository

        async with self._async_session_pool() as session:
            return await AgentMessagesRepository(session).async_find_file_by_unique_id(chat_id, file_unique_id)

    async def list_messages(self, chat_id, query):
        """Read one page of the chat's history; nothing is written."""
        from db.repositories import AgentMessagesRepository

        async with self._async_session_pool() as session:
            return await AgentMessagesRepository(session).async_list(chat_id, query)
