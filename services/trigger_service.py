"""Hashtag triggers stored in Grist.

A trigger fires when a chat message contains any of its hashtags (``#новичкам``
and friends; a row may hold several, space or comma separated). Triggers and their
texts live in the ``Triggers`` table of the MTL-admins Grist document; the chats they
work in are the rows of the ``Media`` table referenced by the ``Chats`` reference list.

The service keeps an in-memory cache with a short TTL because Grist is cheap but
still an HTTP call on a hot path. A failed reload never drops the cached
triggers: the bot keeps answering with the last known good data.
"""

from __future__ import annotations

import re
import time
from dataclasses import dataclass
from typing import Any, Callable, Protocol

from aiogram.enums import MessageEntityType
from aiogram.exceptions import TelegramAPIError
from aiogram.types import Message, MessageEntity
from loguru import logger

from other.grist_tools import GristTableConfig, MTLGrist

TELEGRAM_MESSAGE_LIMIT = 4096
DEFAULT_TTL_SECONDS = 30.0
DEFAULT_COOLDOWN_SECONDS = 60


class TriggerGristProtocol(Protocol):
    """Minimal Grist client used by the service (whole-table reads only)."""

    async def fetch_data(
        self, table: GristTableConfig, filter_dict: dict[str, list[Any]] | None = None
    ) -> list[dict[str, Any]]: ...


@dataclass(frozen=True)
class Trigger:
    """One enabled row of the ``Triggers`` table."""

    row_id: int
    hashtags: tuple[str, ...]  # as written in Grist, one spelling per normalized key
    keys: frozenset[str]  # normalized hashtags used for matching
    chat_ids: frozenset[int]
    text: str

    @property
    def hashtag(self) -> str:
        """Hashtags as shown in the /triggers menu: all of them, space separated."""
        return " ".join(self.hashtags)


def normalize_hashtag(value: Any) -> str:
    """Normalize a hashtag for matching: no leading ``#``, case-insensitive."""
    if value is None:
        return ""
    return str(value).strip().lstrip("#").casefold()


def split_hashtags(value: Any) -> list[str]:
    """Hashtags stored in one Grist cell, space or comma separated: ``#новичкам #новичок``."""
    if value is None:
        return []
    return [tag for tag in re.split(r"[\s,;]+", str(value).strip()) if tag]


def _int_or_none(value: Any) -> int | None:
    """Parse a Grist numeric/text value into an int, rejecting fractions and junk."""
    if value is None or isinstance(value, bool):
        return None
    if isinstance(value, int):
        return value
    if isinstance(value, float):
        return int(value) if value.is_integer() else None
    text = str(value).strip()
    if not text:
        return None
    try:
        return int(text)
    except ValueError:
        try:
            number = float(text)
        except ValueError:
            return None
        return int(number) if number.is_integer() else None


def reference_ids(value: Any) -> list[int]:
    """Row ids of a Grist reference list: ``["L", 1, 2]``, ``[1, 2]`` or a single id."""
    if value is None:
        return []
    values = value if isinstance(value, (list, tuple)) else [value]
    ids: list[int] = []
    for item in values:
        if isinstance(item, str) and not item.strip().lstrip("-").isdigit():
            continue  # the "L" marker of a reference list
        parsed = _int_or_none(item)
        if parsed is not None:
            ids.append(parsed)
    return ids


def extract_hashtags(text: str | None, entities: list[MessageEntity] | None) -> set[str]:
    """Normalized hashtags Telegram marked in ``text`` (captions are not supported)."""
    if not text or not entities:
        return set()
    keys: set[str] = set()
    for entity in entities:
        if entity.type != MessageEntityType.HASHTAG:
            continue
        try:
            raw = entity.extract_from(text)
        except Exception as exc:  # pragma: no cover - defensive, offsets come from Telegram
            logger.warning(f"triggers: cannot read hashtag entity: {exc}")
            continue
        key = normalize_hashtag(raw)
        if key:
            keys.add(key)
    return keys


class TriggerService:
    """Loads triggers from Grist, matches hashtags and answers with the stored text."""

    def __init__(
        self,
        grist: TriggerGristProtocol | None = None,
        *,
        ttl_seconds: float = DEFAULT_TTL_SECONDS,
        cooldown_seconds: int = DEFAULT_COOLDOWN_SECONDS,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        if grist is None:
            from services.external_services import GristService

            grist = GristService()
        self._grist = grist
        self._ttl_seconds = ttl_seconds
        self._cooldown_seconds = cooldown_seconds
        self._clock = clock
        self._triggers: list[Trigger] = []
        self._by_chat: dict[int, list[Trigger]] = {}
        self._loaded_at: float | None = None
        self._cooldown_until: dict[tuple[int, int], float] = {}

    # --- loading ---

    async def reload(self) -> bool:
        """Reload triggers from Grist. Keeps the cached triggers when Grist fails.

        ``Media`` holds hundreds of rows (not only Telegram), so it is requested only
        for the rows the enabled triggers reference; without references it is not requested at all.
        """
        try:
            trigger_rows = await self._grist.fetch_data(MTLGrist.TRIGGERS)
            media_ids = sorted(
                {media_id for row in trigger_rows if row.get("Enabled") for media_id in reference_ids(row.get("Chats"))}
            )
            media_rows = await self._grist.fetch_data(MTLGrist.MTL_ADMINS_MEDIA, {"id": media_ids}) if media_ids else []
        except Exception as exc:
            logger.warning(f"triggers: failed to load from Grist, keeping cached triggers: {exc}")
            return False

        media_chats = self._parse_media(media_rows)
        triggers = self._parse_triggers(trigger_rows, media_chats)
        by_chat: dict[int, list[Trigger]] = {}
        for trigger in triggers:
            for chat_id in trigger.chat_ids:
                by_chat.setdefault(chat_id, []).append(trigger)

        self._triggers = triggers
        self._by_chat = by_chat
        self._loaded_at = self._clock()
        logger.info(f"triggers: loaded {len(triggers)} triggers for {len(by_chat)} chats")
        return True

    async def ensure_fresh(self) -> None:
        """Reload when the cache is empty or older than the TTL."""
        if self._loaded_at is not None and self._clock() - self._loaded_at < self._ttl_seconds:
            return
        await self.reload()

    @staticmethod
    def _parse_media(rows: list[dict[str, Any]]) -> dict[int, int]:
        """Map ``Media`` row id -> Telegram chat id (``TgId``); rows without a numeric ``TgId`` are dropped."""
        chats: dict[int, int] = {}
        for row in rows:
            row_id = _int_or_none(row.get("id"))
            chat_id = _int_or_none(row.get("TgId"))
            if row_id is None or chat_id is None:
                continue  # not a Telegram chat
            chats[row_id] = chat_id
        return chats

    @staticmethod
    def _parse_triggers(rows: list[dict[str, Any]], media_chats: dict[int, int]) -> list[Trigger]:
        """Build sorted triggers from ``Triggers`` rows, skipping invalid ones."""
        triggers: list[Trigger] = []
        for row in rows:
            row_id = _int_or_none(row.get("id"))
            if row_id is None:
                logger.warning(f"triggers: skipping row without numeric id: {row}")
                continue
            if not row.get("Enabled"):
                logger.debug(f"triggers: row {row_id} is disabled, skipped")
                continue
            spellings: dict[str, str] = {}
            for tag in split_hashtags(row.get("Hashtag")):
                key = normalize_hashtag(tag)
                if key:
                    spellings.setdefault(key, tag)
            text = str(row.get("Text") or "").strip()
            if not spellings or not text:
                logger.warning(f"triggers: skipping row {row_id} without Hashtag or Text")
                continue

            chat_ids: set[int] = set()
            for media_id in reference_ids(row.get("Chats")):
                chat_id = media_chats.get(media_id)
                if chat_id is None:
                    logger.warning(f"triggers: row {row_id} references Media {media_id} without numeric TgId")
                    continue
                chat_ids.add(chat_id)
            if not chat_ids:
                logger.warning(f"triggers: skipping row {row_id} without usable chats")
                continue

            triggers.append(
                Trigger(
                    row_id=row_id,
                    hashtags=tuple(spellings.values()),
                    keys=frozenset(spellings),
                    chat_ids=frozenset(chat_ids),
                    text=text,
                )
            )

        triggers.sort(key=lambda trigger: trigger.row_id)
        return triggers

    # --- lookups ---

    async def find(self, chat_id: int, text: str | None, entities: list[MessageEntity] | None) -> Trigger | None:
        """First trigger (by row id) with a hashtag present in the message text."""
        keys = extract_hashtags(text, entities)
        if not keys:
            return None
        await self.ensure_fresh()
        for trigger in self._by_chat.get(chat_id, ()):
            if keys & trigger.keys:
                return trigger
        return None

    async def list_for_chat(self, chat_id: int) -> list[Trigger]:
        """Triggers of the chat in row order, one /triggers menu button per trigger."""
        await self.ensure_fresh()
        return list(self._by_chat.get(chat_id, ()))

    async def get_for_chat(self, chat_id: int, row_id: int) -> Trigger | None:
        """Trigger of the chat by its Grist row id (for menu callbacks)."""
        await self.ensure_fresh()
        for trigger in self._by_chat.get(chat_id, ()):
            if trigger.row_id == row_id:
                return trigger
        return None

    # --- cooldown ---

    def is_cooling_down(self, chat_id: int, row_id: int) -> bool:
        until = self._cooldown_until.get((chat_id, row_id))
        return until is not None and self._clock() < until

    def mark_fired(self, chat_id: int, row_id: int) -> None:
        self._cooldown_until[(chat_id, row_id)] = self._clock() + self._cooldown_seconds

    # --- answering ---

    async def handle(self, message: Message) -> bool:
        """Reply to a message containing a configured hashtag.

        Returns ``True`` when a text was sent. Captions, non-matching hashtags and
        cooldown hits return ``False`` without sending anything.
        """
        trigger = await self.find(message.chat.id, message.text, message.entities)
        if trigger is None:
            return False

        user_id = message.from_user.id if message.from_user else None
        if self.is_cooling_down(message.chat.id, trigger.row_id):
            logger.info(
                "trigger suppressed by cooldown chat_id={} user_id={} message_id={} hashtag={} row_id={}",
                message.chat.id,
                user_id,
                message.message_id,
                trigger.hashtag,
                trigger.row_id,
            )
            return False

        self.mark_fired(message.chat.id, trigger.row_id)

        from other.aiogram_tools import split_html

        chunks = split_html(trigger.text, TELEGRAM_MESSAGE_LIMIT) or [trigger.text]
        try:
            await message.reply(chunks[0])
            for chunk in chunks[1:]:
                await message.answer(chunk)
        except TelegramAPIError as exc:
            logger.warning(
                "trigger reply failed chat_id={} row_id={} message_id={}: {}",
                message.chat.id,
                trigger.row_id,
                message.message_id,
                exc,
            )
            return False

        logger.info(
            "trigger fired chat_id={} user_id={} message_id={} hashtag={} row_id={}",
            message.chat.id,
            user_id,
            message.message_id,
            trigger.hashtag,
            trigger.row_id,
        )
        return True
